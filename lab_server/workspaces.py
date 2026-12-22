"""Multi-tenancy — a workspace is a tenant with its own token and isolated data.

RFC §16's commercial half is a HOSTED workspace: many customers on one server,
each seeing only their own suites, runs, evidence and artifacts. The single-token
demo could not express "who is this" — so it could not isolate one tenant's data
from another's, and had nothing to attach an entitlement to (feature 3).

A `Workspace` is identified by its control token. `Workspaces` owns the token →
workspace map and a per-workspace pair of stores (RuntimeJobStore + ScreenStore),
each rooted in its own durable subdirectory. The server handler resolves the
request's workspace from its bearer token (or a runtime's ingest key) and sets a
THREAD-LOCAL current workspace; the store routers below delegate to that
workspace's stores, so the ~40 existing `jobs.`/`shelf.` call sites route to the
right tenant without changing.

Back-compat: a server given a single control token runs one default workspace —
every existing single-token client and test is that one tenant, unchanged.
"""

from __future__ import annotations

import hashlib

import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from typing import TYPE_CHECKING

from lab_server.screens import ScreenStore

if TYPE_CHECKING:
    from lab_server.runtime_jobs import RuntimeJobStore

# The default entitlement plan. `None` limits mean UNLIMITED and an empty
# capability list means every gated feature is off — but the default grants all
# capabilities, so tenancy alone changes nothing until a restricted plan is set.
# A restricted plan sets a numeric limit (e.g. max_suites: 2) or drops a
# capability.
#: Every capability a plan may grant, and — stated, because it was not — which
#: ones LAB ITSELF enforces. A capability a plan advertises and no route reads is
#: a chip on the Workspace screen that means nothing, and there is no way to tell
#: the two apart by looking at the list.
ALL_CAPABILITIES = (
    # ENFORCED here (`require_capability`, answering 402):
    "hosted_execution",   # POST /hosted-runtimes — the platform runs managed runtimes
    "private_registry",   # POST /scenarios|suites/{id}/publish — the org's shared catalog
    "governance",         # dispatching a suite that DECLARES governance (the open
                          # format still validates and stores anywhere: the gate is
                          # on execution, not on authorship)
    # CARRIED, NOT GATED by Lab: operating production agents is governed-NODE
    # operation, which happens in the Control Plane, and `architecture-boundary.md`
    # puts entitlement at platform level. Lab grants it so an identity tier and the
    # plan catalog can express it end to end; no Lab route consults it today.
    # Whether the HOSTED Control-Plane handoff belongs behind it is an open
    # pricing question, recorded in `docs/POST_MVP_PLAN.md` §B10 rather than
    # decided here.
    "control_plane",
)

# RBAC roles, most-privileged first. A member's token carries a role within its
# workspace; SSO/OIDC is the identity source that MINTS these member tokens (the
# external IdP maps a login to a workspace + role) — modelled here as member
# provisioning, so the authorization substrate is real even without an IdP wired.
ROLES = ("owner", "admin", "member", "viewer")
_ROLE_RANK = {role: i for i, role in enumerate(ROLES)}  # lower rank = more power


def role_at_least(role: str, minimum: str) -> bool:
    """Whether `role` is at least as privileged as `minimum`."""
    return _ROLE_RANK.get(role, len(ROLES)) <= _ROLE_RANK.get(minimum, -1)

DEFAULT_PLAN: dict[str, object] = {
    "name": "default",
    "max_suites": None,           # None = unlimited
    "max_artifacts": None,        # artifact retention (feature 5)
    "max_hosted_runtimes": None,  # hosted execution pool size (feature 4)
    "capabilities": list(ALL_CAPABILITIES),
}

# The fallback tier a workspace drops to when its subscription is not active, so
# a lapsed payment loses paid features rather than keeping them. The catalog MUST
# contain a plan with this id.
FREE_PLAN = "free"

# axor-identity's tier names → plan ids in the catalog, for a tier the catalog
# has no plan of its own for. Identity calls the free tier "community"; the
# catalog calls it "free". `coding`, `business` and `security` were plans until
# Team replaced them: a license or a subscription for one of them is Team.
TIER_ALIASES: dict[str, str] = {
    "community": FREE_PLAN, "coding": "team", "business": "team", "security": "team"}

# The plan a GUEST (anonymous, unregistered) hosted session runs on. It is a
# product mechanism, not a priced tier, so it is fixed in code rather than the
# operator catalog: enough to TRY hosted execution once, nothing that persists
# (max_artifacts 0 — and a guest workspace's stores are in-memory anyway, so a
# guest session saves nothing and vanishes on expiry/restart).
TRIAL_PLAN: dict[str, object] = {
    "name": "trial",
    "max_suites": 3,
    "max_artifacts": 0,
    "max_hosted_runtimes": 1,
    "capabilities": ["hosted_execution"],
}

# An EXAMPLE plan catalog — placeholder numbers with NO pricing authority. The
# prices, tier names and limits here are invented for a runnable default and a
# test fixture; they are not a product's real pricing. An operator supplies the
# real catalog (make_runtime_server(plan_catalog=…) / `serve --plans-file`), and
# the billing gate reads whatever catalog is configured. Baking real tiers into
# code would be a pricing decision this code has no business making.
EXAMPLE_PLAN_CATALOG: dict[str, dict[str, object]] = {
    "free": {
        "name": "free", "price_usd": 0,
        "max_suites": 3, "max_artifacts": 10,
        # what a guest tried, kept: one hosted runtime and a small monthly allowance
        "max_hosted_runtimes": 1, "max_hosted_runs_per_month": 50,
        "capabilities": ["hosted_execution"],
    },
    "starter": {
        "name": "starter", "price_usd": 49,
        "max_suites": 25, "max_artifacts": 200, "max_hosted_runtimes": 2,
        "capabilities": ["private_registry"],
    },
    "pro": {
        "name": "pro", "price_usd": 199,
        "max_suites": None, "max_artifacts": None, "max_hosted_runtimes": 10,
        "capabilities": ["hosted_execution", "private_registry"],
    },
}


class GuestCapacityError(Exception):
    """Every anonymous trial slot is taken. 429 — a real, temporary condition,
    not a rejection of the caller."""

    status = 429

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class EntitlementError(Exception):
    """A gated action refused by the workspace's plan. 402 Payment Required —
    the request is well-formed and authorised, the PLAN does not include it."""

    status = 402  # Payment Required

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def plan_limit(workspace: "Workspace", key: str) -> int | None:
    """The numeric ceiling for `key`, or None for unlimited/unset."""
    value = workspace.plan.get(key)
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def has_capability(workspace: "Workspace", capability: str) -> bool:
    caps = workspace.plan.get("capabilities")
    return isinstance(caps, list) and capability in caps


def require_within(workspace: "Workspace", key: str, current_count: int) -> None:
    """Refuse when adding one more would exceed the plan's `key` limit."""
    ceiling = plan_limit(workspace, key)
    if ceiling is not None and current_count >= ceiling:
        raise EntitlementError(
            f"plan '{workspace.plan.get('name', '?')}' allows {ceiling} for {key}; "
            f"this workspace already has {current_count}. Upgrade the plan to add more."
        )


def require_capability(workspace: "Workspace", capability: str) -> None:
    if not has_capability(workspace, capability):
        raise EntitlementError(
            f"capability {capability!r} is not in plan '{workspace.plan.get('name', '?')}'"
        )


def token_digest(token: str) -> str:
    """What a credential is stored AS. Never the token itself.

    A token is shown once at creation and thereafter only compared, so nothing
    needs the original. Hashing is applied to the in-memory map too, not just
    the durable one: two lookup keys for one credential is how a backend starts
    disagreeing with itself about who someone is.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class Workspace:
    id: str
    name: str
    token: str
    plan: dict[str, object] = field(default_factory=lambda: dict(DEFAULT_PLAN))
    is_admin: bool = False  # may create/list other workspaces
    org: str | None = None  # workspaces in the same org share a private registry
    # the billing subscription that DRIVES `plan`. status in
    # active/past_due/canceled; a non-active subscription falls back to free.
    subscription: dict[str, object] = field(
        default_factory=lambda: {"plan_id": "free", "status": "active"})
    created_at: float = field(default_factory=time.time)

    def public(self) -> dict[str, object]:
        """What is safe to show a client — never the token."""
        return {"id": self.id, "name": self.name, "plan": self.plan,
                "is_admin": self.is_admin, "org": self.org,
                "subscription": self.subscription, "created_at": self.created_at}


class Workspaces:
    """The tenant registry: tokens, per-workspace stores, and the current-request
    workspace (thread-local, set by the handler after it authenticates)."""

    def __init__(self, data_dir: str | Path | None = None, *, dsn: str | None = None,
                 plan_catalog: dict[str, dict[str, object]] | None = None) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else None
        # With a DSN every workspace's documents are rows scoped by workspace id,
        # so a per-workspace directory is not created at all. The DSN wins: a
        # deployment configured for both would otherwise write to one and read
        # from the other depending on which store a request reached.
        self._dsn = dsn
        # the operator's plan catalog. Defaults to the EXAMPLE (placeholder
        # pricing) so a bare server runs, but a real deployment supplies its own —
        # the code makes no pricing claim of its own.
        self.plan_catalog = plan_catalog if plan_catalog is not None else dict(
            EXAMPLE_PLAN_CATALOG)
        self._lock = threading.Lock()
        # a token maps to (workspace id, role) — the workspace's own token is its
        # owner; member tokens carry lesser roles
        self._by_token: dict[str, tuple[str, str]] = {}
        self._by_id: dict[str, Workspace] = {}
        self._stores: dict[str, tuple[RuntimeJobStore, ScreenStore]] = {}
        self._org_stores: dict[str, ScreenStore] = {}  # org id -> shared registry
        self._key_ws: dict[str, str] = {}   # runtime ingest_key -> workspace id
        self._members: dict[str, dict[str, str]] = {}  # ws id -> {token: role}
        self._audit: dict[str, list[dict[str, object]]] = {}  # ws id -> entries
        self._checkouts: dict[str, dict[str, object]] = {}  # session id -> pending buy
        self._guest_expiry: dict[str, float] = {}  # guest ws id -> expiry epoch
        self._current = threading.local()
        if self._dsn is not None:
            self._load_registry()

    # -- durable registry -------------------------------------------------
    def _conn(self):  # noqa: ANN202 - psycopg types are optional at import time
        from lab_server.db import pool

        return pool(self._dsn).connection()  # type: ignore[arg-type]

    def _load_registry(self) -> None:
        """Rebuild tenants and their credentials at startup.

        Loaded eagerly, unlike documents and runs: the registry is small (a row
        per tenant), and every single request authenticates against it. A lazy
        registry would mean a database round-trip on the auth path of every
        request to say "no such token".
        """
        with self._conn() as conn:
            for ws_id, stored in conn.execute(
                    "select ws_id, workspace from lab_workspaces").fetchall():
                workspace = Workspace(
                    id=ws_id, name=str(stored.get("name") or ws_id),
                    # the token is NOT stored; a rehydrated workspace has no
                    # usable one of its own, which is what shown-once means
                    token=secrets.token_hex(24),
                    plan=dict(stored.get("plan") or DEFAULT_PLAN),
                    is_admin=bool(stored.get("is_admin")),
                    org=stored.get("org"),
                    subscription=dict(stored.get("subscription") or {}),
                    created_at=float(stored.get("created_at") or 0.0))
                self._by_id[ws_id] = workspace
                self._members.setdefault(ws_id, {})
            for digest, ws_id, role, kind in conn.execute(
                    "select token_sha256, ws_id, role, kind from lab_members"
            ).fetchall():
                self._by_token[digest] = (ws_id, role)
                self._members.setdefault(ws_id, {})
                # the workspace's OWN credential authenticates but is not a
                # member row: `members_of` already counts the owner implicitly,
                # and loading it here reported the tenant as having two
                if kind != "workspace":
                    self._members[ws_id][digest] = role
            for digest, ws_id in conn.execute(
                    "select key_sha256, ws_id from lab_runtime_keys").fetchall():
                self._key_ws[digest] = ws_id

    def _save_workspace_locked(self, workspace: Workspace) -> None:
        if self._dsn is None:
            return
        from psycopg.types.json import Jsonb

        with self._conn() as conn:
            conn.execute(
                "insert into lab_workspaces (ws_id, workspace) values (%s,%s) "
                "on conflict (ws_id) do update set workspace=excluded.workspace, "
                "updated_at=now()",
                (workspace.id, Jsonb(workspace.public())))

    def _save_member_locked(self, digest: str, ws_id: str, role: str,
                            kind: str = "member") -> None:
        if self._dsn is None:
            return
        with self._conn() as conn:
            conn.execute(
                "insert into lab_members (token_sha256, ws_id, role, kind) "
                "values (%s,%s,%s,%s) "
                "on conflict (token_sha256) do update set ws_id=excluded.ws_id, "
                "role=excluded.role, kind=excluded.kind",
                (digest, ws_id, role, kind))

    def _forget_member_locked(self, digest: str) -> None:
        if self._dsn is None:
            return
        with self._conn() as conn:
            conn.execute("delete from lab_members where token_sha256=%s", (digest,))

    # -- billing ----------------------------------------------------------
    def plan_id_of(self, tier: str) -> str:
        """The catalog plan a tier or a stored plan id is on now. A plan the
        operator's own catalog defines wins over the alias."""
        return tier if tier in self.plan_catalog else TIER_ALIASES.get(tier, tier)

    def apply_plan(self, ws_id: str, plan_id: str, status: str = "active") -> Workspace | None:
        """Set a workspace's ACTIVE plan from the catalog and its subscription
        state. An 'active' subscription applies the bought plan; anything else
        falls back to free — a lapsed payment loses paid features, never keeps
        them. This is the ONE place `plan` changes after creation, called by the
        billing webhook (payment confirmed) or an admin (manual grant)."""
        plan_id = self.plan_id_of(plan_id)
        with self._lock:
            workspace = self._by_id.get(ws_id)
            if workspace is None:
                return None
            effective = plan_id if status == "active" else FREE_PLAN
            fallback = self.plan_catalog.get(FREE_PLAN, dict(DEFAULT_PLAN))
            workspace.plan = dict(self.plan_catalog.get(effective, fallback))
            workspace.subscription = {"plan_id": plan_id, "status": status}
            # a paid plan that a restart reverted to free is a billing incident,
            # not a cache miss
            self._save_workspace_locked(workspace)
            return workspace

    def open_checkout(self, ws_id: str, plan_id: str, session_id: str) -> dict[str, object]:
        """Record a PENDING purchase. In a real deployment the provider hosts the
        payment page; here the session id is what the webhook later references."""
        with self._lock:
            self._checkouts[session_id] = {"ws_id": ws_id, "plan_id": plan_id,
                                           "status": "pending"}
            return dict(self._checkouts[session_id])

    def checkout(self, session_id: str) -> dict[str, object] | None:
        with self._lock:
            found = self._checkouts.get(session_id)
            return dict(found) if found else None

    def settle_checkout(self, session_id: str) -> None:
        with self._lock:
            if session_id in self._checkouts:
                self._checkouts[session_id]["status"] = "settled"

    # -- registry ---------------------------------------------------------
    def add(self, workspace: Workspace) -> Workspace:
        with self._lock:
            digest = token_digest(workspace.token)
            self._by_token[digest] = (workspace.id, "owner")
            self._by_id[workspace.id] = workspace
            self._members.setdefault(workspace.id, {})
            self._save_workspace_locked(workspace)
            self._save_member_locked(digest, workspace.id, "owner", kind="workspace")
        return workspace

    def ensure_org_workspace(self, org_id: str, name: str | None = None,
                             tier: str | None = None) -> Workspace:
        """Get (or provision) the workspace an axor-identity org maps to.

        A login token IS the credential — verified per request against the
        identity JWKS — so this workspace carries no usable static token; its
        `id` is the org id and its `org` is set, so same-org logins share one
        tenant and its private registry. If `tier` names a plan in the operator
        catalog, the workspace is put on it (so identity's tier drives the Lab's
        entitlement gate); otherwise it stays on free. Unknown tier ≠ full
        access — it fails closed to free."""
        with self._lock:
            workspace = self._by_id.get(org_id)
            created = workspace is None
            if workspace is None:
                workspace = Workspace(id=org_id, name=name or org_id,
                                      token=secrets.token_hex(24), org=org_id)
                self._by_id[org_id] = workspace
                self._members.setdefault(org_id, {})
                # an identity org's workspace is durable too — otherwise the
                # first request after a deploy re-provisions it from scratch and
                # its audit history has nothing to attach to
                self._save_workspace_locked(workspace)
            current_plan = str(workspace.subscription.get("plan_id", FREE_PLAN))
        if tier is not None:
            plan_id = self.plan_id_of(tier)
            if plan_id not in self.plan_catalog:
                plan_id = FREE_PLAN
            # A login may RAISE a workspace to the plan identity says the org
            # is on, and a new workspace starts on it; a login never LOWERS one.
            # Identity's tier said "community" for every org and that is in no
            # catalog, so each login re-applied free — a Team workspace bought
            # through the Lab's own billing fell back to free on its next login.
            if created or (plan_id != FREE_PLAN and current_plan != plan_id):
                self.apply_plan(org_id, plan_id)
        return workspace

    def resolve_token(self, token: str | None) -> Workspace | None:
        entry = self._resolve(token)
        return entry[0] if entry else None

    def role_of(self, token: str | None) -> str | None:
        entry = self._resolve(token)
        return entry[1] if entry else None

    def _resolve(self, token: str | None) -> tuple[Workspace, str] | None:
        if not token:
            return None
        with self._lock:
            binding = self._by_token.get(token_digest(token))
            if binding is None:
                return None
            ws_id, role = binding
            # an expired guest session resolves to nothing — and is reaped so its
            # in-memory data cannot be reached again
            expiry = self._guest_expiry.get(ws_id)
            if expiry is not None and time.time() > expiry:
                self._evict_guest(ws_id, token)
                return None
            workspace = self._by_id.get(ws_id)
        return (workspace, role) if workspace is not None else None

    #: How many guest sessions may be ALIVE at once. `/guest-session` is the one
    #: route a deployment exposes with no credential at all, and each call held a
    #: Workspace plus two in-memory stores for half an hour with nothing to stop
    #: a caller from repeating it. Refusing past a ceiling is the difference
    #: between an anonymous trial and free unbounded memory.
    MAX_LIVE_GUESTS = 200

    def sweep_guests(self, now: float | None = None) -> int:
        """Drop every EXPIRED guest session; return how many went.

        Eviction used to happen only in `_resolve`, when that guest's own token
        came back — so a session nobody returned to was never reaped at all. The
        common case for an abandoned trial is exactly that: the tab is closed,
        the token is never presented again, and its stores are held forever.
        """
        moment = time.time() if now is None else now
        with self._lock:
            expired = [ws_id for ws_id, at in self._guest_expiry.items() if moment > at]
            for ws_id in expired:
                for token, (bound, _role) in list(self._by_token.items()):
                    if bound == ws_id:
                        self._evict_guest(ws_id, token)
                # a guest with no token binding left still has to lose its stores
                self._evict_guest(ws_id, "")
        return len(expired)

    def live_guests(self) -> int:
        with self._lock:
            return len(self._guest_expiry)

    def create_guest(self, ttl_seconds: int = 1800) -> dict[str, object]:
        """Mint an anonymous, EPHEMERAL hosted session — no user, no
        registration. Its workspace is on the fixed TRIAL_PLAN and its stores are
        in-memory (it persists nothing, even when the server has a data_dir), and
        it expires after `ttl_seconds`. Returns the one-time token the browser
        carries as its bearer."""
        from lab_server.runtime_jobs import RuntimeJobStore  # lazy: import cycle

        # reclaim before allocating, so a steady trickle of abandoned trials
        # cannot fill the ceiling with sessions that already ended
        self.sweep_guests()
        if self.live_guests() >= self.MAX_LIVE_GUESTS:
            raise GuestCapacityError(
                f"all {self.MAX_LIVE_GUESTS} guest sessions are in use; "
                "try again shortly, or sign in"
            )
        with self._lock:
            ws_id = "guest_" + secrets.token_hex(6)
            token = secrets.token_hex(24)
            workspace = Workspace(
                id=ws_id, name="Guest session", token=token,
                plan=dict(TRIAL_PLAN),
                subscription={"plan_id": "trial", "status": "active"})
            self._by_id[ws_id] = workspace
            # a guest is EPHEMERAL by design: never written to the registry,
            # so it cannot outlive the process that minted it
            self._by_token[token_digest(token)] = (ws_id, "owner")
            self._members.setdefault(ws_id, {})
            self._stores[ws_id] = (RuntimeJobStore(), ScreenStore(persist_dir=None))
            expires = time.time() + ttl_seconds
            self._guest_expiry[ws_id] = expires
        return {"token": token, "workspace_id": ws_id, "expires_at": expires,
                "plan": dict(TRIAL_PLAN)}

    def claim_guest(self, guest_token: str, into_ws_id: str) -> dict[str, object]:
        """Move what a guest session made into a real workspace, then end it.

        A visitor lands in Lab as a guest and signs in once something is worth
        keeping — which, before this, was the moment it was lost: the account is
        another workspace, and the guest's stores lived in memory.

        Copies the guest's suites, scenarios, EvidenceCases, regressions,
        artifacts and publications (the account's own documents win on an id
        clash) and its FINISHED runs. A run still in flight stays behind and is
        reported, not split. The guest token stops working afterwards, so one
        session cannot be claimed twice.

        Raises KeyError when `guest_token` is not a live guest session, and
        ValueError when the target is itself a guest.
        """
        entry = self._resolve(guest_token)
        if entry is None or entry[0].id not in self._guest_expiry:
            raise KeyError("not a live guest session")
        guest_id = entry[0].id
        if into_ws_id in self._guest_expiry or into_ws_id == guest_id:
            raise ValueError("a guest session can only be claimed by an account")
        with self._lock:
            guest_stores = self._stores.get(guest_id)
        if guest_stores is None:
            raise KeyError("not a live guest session")
        guest_jobs, guest_shelf = guest_stores
        jobs, shelf = self.stores(into_ws_id)
        documents = shelf.absorb(guest_shelf)
        runs, left_running = jobs.absorb_finished(guest_jobs)
        with self._lock:
            self._evict_guest(guest_id, guest_token)
        return {"documents": documents, "runs": runs, "left_running": left_running}

    def _evict_guest(self, ws_id: str, token: str) -> None:  # noqa: D401
        """Drop an expired guest session (caller holds the lock)."""
        self._by_token.pop(token_digest(token), None)
        self._by_id.pop(ws_id, None)
        self._stores.pop(ws_id, None)
        self._members.pop(ws_id, None)
        self._guest_expiry.pop(ws_id, None)

    # -- members (RBAC) ---------------------------------------------------
    def add_member(self, ws_id: str, token: str, role: str) -> None:
        with self._lock:
            digest = token_digest(token)
            self._by_token[digest] = (ws_id, role)
            self._members.setdefault(ws_id, {})[digest] = role
            self._save_member_locked(digest, ws_id, role)

    def remove_member(self, ws_id: str, token: str) -> bool:
        with self._lock:
            digest = token_digest(token)
            existed = self._members.get(ws_id, {}).pop(digest, None) is not None
            if existed:
                self._by_token.pop(digest, None)
                self._forget_member_locked(digest)
            return existed

    def members_of(self, ws_id: str) -> list[dict[str, object]]:
        """Roles present, WITHOUT the tokens — a member list is not a key dump."""
        with self._lock:
            roles = list(self._members.get(ws_id, {}).values())
        counts: dict[str, int] = {}
        for role in ["owner", *roles]:  # the workspace's own token is the owner
            counts[role] = counts.get(role, 0) + 1
        return [{"role": r, "count": n} for r, n in counts.items()]

    # -- audit log (compliance) ------------------------------------------
    def audit(self, ws_id: str, actor_role: str, action: str, at: float,
              detail: str = "") -> None:
        entry = {"at": at, "actor_role": actor_role, "action": action,
                 "detail": detail}
        with self._lock:
            self._audit.setdefault(ws_id, []).append(entry)
            if self._dsn is not None:
                # append-only, and written through rather than buffered: an audit
                # log that a crash can shorten is not one
                with self._conn() as conn:
                    conn.execute(
                        "insert into lab_audit (ws_id, at, actor_role, action, detail) "
                        "values (%s,%s,%s,%s,%s)",
                        (ws_id, at, actor_role, action, detail))

    def audit_log(self, ws_id: str) -> list[dict[str, object]]:
        if self._dsn is not None:
            with self._conn() as conn:
                rows = conn.execute(
                    "select at, actor_role, action, detail from lab_audit "
                    "where ws_id=%s order by id", (ws_id,)).fetchall()
            return [{"at": r[0], "actor_role": r[1], "action": r[2], "detail": r[3]}
                    for r in rows]
        with self._lock:
            return list(self._audit.get(ws_id, []))

    def get(self, ws_id: str) -> Workspace | None:
        with self._lock:
            return self._by_id.get(ws_id)

    def list(self) -> list[Workspace]:
        with self._lock:
            return list(self._by_id.values())

    # -- per-workspace stores --------------------------------------------
    def stores(self, ws_id: str) -> tuple[RuntimeJobStore, ScreenStore]:
        """The (jobs, shelf) for a workspace, created on first use. A workspace's
        ScreenStore is rooted in its OWN subdirectory, so one tenant's suites
        never land in another's."""
        from lab_server.runtime_jobs import RuntimeJobStore  # lazy: avoids an import cycle

        with self._lock:
            existing = self._stores.get(ws_id)
            if existing is not None:
                return existing
            if self._dsn is not None:
                shelf = ScreenStore(dsn=self._dsn, workspace_id=ws_id)
                jobs = RuntimeJobStore(dsn=self._dsn, workspace_id=ws_id)
            else:
                persist = str(self._data_dir / ws_id) if self._data_dir is not None else None
                shelf = ScreenStore(persist_dir=persist)
                jobs = RuntimeJobStore()
            pair = (jobs, shelf)
            self._stores[ws_id] = pair
            return pair

    def org_registry(self, org_id: str) -> ScreenStore:
        """The shared suite registry for an ORG — private to it, visible to every
        workspace whose `org` matches (RFC §16 private registries). Rooted in its
        own durable subdir, so one org's registry never leaks to another's."""
        with self._lock:
            existing = self._org_stores.get(org_id)
            if existing is not None:
                return existing
            if self._dsn is not None:
                shelf = ScreenStore(dsn=self._dsn, workspace_id=f"org/{org_id}")
            else:
                persist = str(self._data_dir / "org" / org_id) if self._data_dir else None
                shelf = ScreenStore(persist_dir=persist)
            self._org_stores[org_id] = shelf
            return shelf

    # -- runtime ingest-key routing --------------------------------------
    def bind_key(self, ingest_key: str, ws_id: str) -> None:
        """A runtime's ingest key belongs to the workspace that connected it, so
        a later runtime call (which carries only the key) resolves to it."""
        with self._lock:
            digest = token_digest(ingest_key)
            self._key_ws[digest] = ws_id
            if self._dsn is not None:
                with self._conn() as conn:
                    conn.execute(
                        "insert into lab_runtime_keys (key_sha256, ws_id) values (%s,%s) "
                        "on conflict (key_sha256) do update set ws_id=excluded.ws_id",
                        (digest, ws_id))

    def workspace_for_key(self, ingest_key: str | None) -> str | None:
        if not ingest_key:
            return None
        with self._lock:
            return self._key_ws.get(token_digest(ingest_key))

    # -- current-request workspace (thread-local) ------------------------
    def set_current(self, ws_id: str) -> None:
        self._current.ws_id = ws_id

    def current_id(self) -> str | None:
        return getattr(self._current, "ws_id", None)

    def current_stores(self) -> tuple[RuntimeJobStore, ScreenStore]:
        ws_id = self.current_id()
        if ws_id is None:
            raise RuntimeError("no current workspace — resolve one before using its stores")
        return self.stores(ws_id)


class _JobsRouter:
    """Stands in for the single `jobs` the handler closed over; routes every call
    to the current request's workspace RuntimeJobStore."""

    def __init__(self, workspaces: Workspaces) -> None:
        self._w = workspaces

    def __getattr__(self, name: str) -> object:
        jobs, _ = self._w.current_stores()
        return getattr(jobs, name)


class _ShelfRouter:
    """Same, for the ScreenStore. `__getattr__` fires only for names not found
    normally, so both routers stay transparent to every existing call site."""

    def __init__(self, workspaces: Workspaces) -> None:
        self._w = workspaces

    def __getattr__(self, name: str) -> object:
        _, shelf = self._w.current_stores()
        return getattr(shelf, name)


def single_workspace(token: str | None, data_dir: str | Path | None = None,
                     plan_catalog: dict[str, dict[str, object]] | None = None,
                     *, dsn: str | None = None) -> Workspaces:
    """A one-tenant registry from a lone control token — the back-compat path.

    When no token is set the workspace is OPEN (the existing unauthenticated
    local-dev mode); its fixed token is a sentinel the handler treats as the
    always-current default rather than a credential to check."""
    workspaces = Workspaces(data_dir=data_dir, plan_catalog=plan_catalog, dsn=dsn)
    # the lone workspace is admin, so a single-token operator can provision more
    workspaces.add(Workspace(id="default", name="Default workspace",
                             token=token or "\x00open\x00", is_admin=True))
    return workspaces


def new_id(prefix: str, existing: set[str]) -> str:
    """A short unique workspace id — deterministic given the set, so no Date/random."""
    n = 1
    while f"{prefix}{n}" in existing:
        n += 1
    return f"{prefix}{n}"
