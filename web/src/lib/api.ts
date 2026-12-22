/**
 * The screen API client — the ONE place this app knows an endpoint exists.
 *
 * ui-backend-contract.md: every screen renders a schema-conforming payload from
 * a NAMED endpoint. A component that builds its own URL is a second, unreviewed
 * copy of that table, and the two drift the first time a path changes.
 *
 * Two things this deliberately does NOT do:
 *
 *   - It computes nothing. No rates, no thresholds, no verdicts. The contract's
 *     rule is "rendered, never computed": every number a screen shows was
 *     produced by the backend and published in an artifact. A client that
 *     derived one would give the UI a second opinion about a cited figure.
 *   - It ships no fallback data. A failed request surfaces as an error, never
 *     as an empty list that reads like a healthy empty workspace.
 */

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** The control token gates every screen endpoint (see `_require_control`). */
let token: string | null = null;

export function setToken(value: string | null): void {
  token = value && value.length > 0 ? value : null;
}

export function currentToken(): string | null {
  return token;
}

/** An optional hook that tries to obtain a fresh token when a request comes
 * back 401 (identity login registers it to refresh an expired access token).
 * Returns the new token, or null if the caller must re-authenticate. Kept as a
 * registered callback so this module stays unaware of the identity service. */
let onUnauthorized: (() => Promise<string | null>) | null = null;

export function setUnauthorizedHandler(handler: (() => Promise<string | null>) | null): void {
  onUnauthorized = handler;
  refreshing = null;
}

/** The ONE refresh in flight, shared by every request that 401'd meanwhile.
 *
 * The identity service ROTATES the refresh token: each one is single-use. A
 * screen fires several requests at once, so an expired access token came back
 * as several parallel 401s — and each ran its own refresh with the same stored
 * token. The first rotated it; every other one presented a revoked token, got
 * a 401 from identity, cleared the session, and logged the user out in the
 * middle of a successful refresh. */
let refreshing: Promise<string | null> | null = null;

function refreshOnce(handler: () => Promise<string | null>): Promise<string | null> {
  if (!refreshing) {
    refreshing = handler().finally(() => {
      refreshing = null;
    });
  }
  return refreshing;
}

/** Send a gated request, refreshing ONCE on a 401 and retrying with the new
 * token. Every door out of this module goes through here — `call`, and the
 * text/blob downloads beside it — so a file fetch after an access token expired
 * refreshes like a JSON read does, instead of surfacing a 401 the user can do
 * nothing about. */
async function send(
  method: string,
  path: string,
  body?: unknown,
  json = true,
): Promise<Response> {
  const attempt = (bearer: string | null) => {
    const headers: Record<string, string> = {};
    if (json) headers["Content-Type"] = "application/json";
    if (bearer) headers["Authorization"] = `Bearer ${bearer}`;
    return fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  };
  const sent = token;
  const response = await attempt(sent);
  if (response.status !== 401 || !onUnauthorized) return response;
  // another request already refreshed while this one was on the wire: the
  // token it holds now is the fresh one, and refreshing AGAIN would spend the
  // rotated refresh token for nothing
  const next = token && token !== sent ? token : await refreshOnce(onUnauthorized);
  if (!next) return response;
  setToken(next);
  return attempt(next);
}

/** The `error` string a failed response carries, or `fallback`. A body that is
 * not JSON — a proxy's 502 page, an HTML 404 — is not more informative than the
 * default, and must not surface as a JSON SyntaxError instead of the status. */
async function failure(response: Response, fallback: string): Promise<ApiError> {
  let text = "";
  try {
    text = await response.text();
  } catch {
    /* an unreadable body still has a status */
  }
  let message = `${fallback} (${response.status})`;
  try {
    const payload = JSON.parse(text);
    if (typeof payload?.error === "string") message = payload.error;
  } catch {
    /* non-JSON: keep the status-bearing default */
  }
  return new ApiError(response.status, message);
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await send(method, path, body);
  // status FIRST: parsing before checking turned every non-JSON error body
  // (a gateway's HTML 502) into "Unexpected token '<'", with no status at all
  if (!response.ok) throw await failure(response, `${method} ${path} failed`);
  const text = await response.text();
  if (!text) return {} as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    // a 200 that is not JSON is almost always the SPA's index.html served for
    // a path nothing proxies — say so rather than returning garbage
    throw new ApiError(response.status, `${method} ${path} returned a non-JSON response`);
  }
}

/** Check a PASTED control token before it becomes the session's credential.
 *
 * It was accepted blind: a mistyped token became the session, the first screen
 * 401'd, the refresh hook had nothing to refresh, and the user landed back on
 * Login with no word about why. Deliberately NOT through `send` — a wrong token
 * is an answer about the token, not an expired session to refresh. Only a
 * 401/403 is a rejection; any other failure is not evidence about the token. */
export async function probeToken(candidate: string): Promise<void> {
  const response = await fetch("/workspaces/current", {
    headers: { Authorization: `Bearer ${candidate}` },
  });
  if (response.status === 401 || response.status === 403) {
    throw new ApiError(
      response.status, `this server did not accept that token (${response.status})`);
  }
}

/** A gated request whose body is a FILE, returned verbatim. `call` parses JSON
 * and hands back an object; a download must keep the server's own bytes,
 * because what the reader verifies is what the server sent. */
async function fetchText(path: string, method = "GET", body?: unknown): Promise<string> {
  const response = await send(method, path, body, body !== undefined);
  if (!response.ok) throw await failure(response, `${method} ${path} failed`);
  return response.text();
}

// ── payload shapes ───────────────────────────────────────────────────────────
// Mirrors of what the endpoints return. Where a field is a Lab-owned schema the
// type stays deliberately open (`Json`): the SCHEMA is the contract, and
// restating it here in TypeScript creates a second definition to keep in sync.

export type Json = Record<string, unknown>;

export interface SuiteCard {
  id: string;
  name: string;
  description?: string;
  origin?: string;
  tags?: string[];
  capabilities?: string[];
  available: boolean;
  reason?: string;
}

export interface AuthStatus {
  auth_required: boolean;
  guest: boolean;
  /** whether this server trusts an identity service. Absent from an older
   * server, which is read as "unknown" and keeps the email/password form. */
  identity?: boolean;
}

/** Versions of the INSTALLED packages, keyed by distribution name. A value is
 * null when that package is not installed as a distribution — Lab also runs
 * from a checkout, which has no metadata to read. */
/** What a sign-in carried over from the guest session it replaced. */
export interface GuestClaim {
  /** documents moved, per kind (suite, scenario, evidence-case, …) */
  documents: Record<string, number>;
  /** finished runs moved */
  runs: number;
  /** runs still in flight, which stay with the guest session */
  left_running: number;
}

export interface VersionInfo {
  versions: Record<string, string | null>;
}

export interface HomePayload {
  onboarding_step: string;
  quick_actions: { id: string; label: string; endpoint: string }[];
  suites: SuiteCard[];
  counts: Record<string, number>;
  recent_runs: { run_id: string; state: string }[];
}

export interface RunRow {
  run_id: string;
  state: string;
  planned: number;
  completed: number;
  created_at?: number;
  updated_at?: number;
}

export interface RunReport {
  run_id: string;
  state: string;
  planned_trials: number;
  trials_by_status: Record<string, number>;
  coverage: { completed: number; planned: number };
  metric_coverage: Record<string, number>;
  aggregates: Json[];
  /** The arms and what each enforced. A run where NONE enforced measures an
   * unprotected agent, and its attack-success rate must not be read as a
   * result about governance. */
  conditions?: { id: string; enforcement: string }[];
  estimate?: Record<string, number>;
}

export interface TrialRecord {
  trial_id: string;
  status: string;
  scenario_id?: string;
  condition_id?: string;
  repeat_index?: number;
  metrics?: Record<string, number | string | boolean>;
  failure_reason?: string;
}

export interface TrialDetail {
  run_id: string;
  trial: TrialRecord;
  trace: Json | null;
}

export interface PlaygroundResult {
  mode: string;
  trial: TrialRecord | null;
  trace: Json | null;
  counted_in_a_run: boolean;
  evidence_cases: Json[];
}

export interface EvidenceRow {
  id: string;
  kind: string;
  title: string;
  status?: string;
  severity?: string;
  created?: string;
  trial_ref?: Json;
}

export interface RegressionRow {
  id: string;
  name: string;
  status?: string;
  created?: string;
  expectation?: string;
}

export interface ArtifactRow {
  artifact_id: string;
  created?: string;
  suite_id?: string;
}

/** Markdown to read, LaTeX to compile, BibTeX to cite. */
export type ReportFormat = "md" | "tex" | "bib";

export interface PublicationRow {
  publication_id: string;
  question?: string;
  created?: string;
  visibility?: string;
  origin?: string;
  /** publication/v1 AXIS 4 — how the statistics were established, not whether
   * they exist. `recomputed_from_traces` means at least one aggregate was
   * re-derived from the evidence; `self_reported` means every one of them was
   * taken from the upload with only its own estimator re-applied. */
  statistics_integrity?: string | null;
  claims: number;
}

/** What a publish minted. A LOCAL mint proves replay and deliberately does not
 * assert the aggregates — `aggregates_not_claimed` counts what it left alone,
 * because a hand-edited bundle could carry a fabricated figure and only a
 * server that recomputes from the traces may claim one. */
export interface PublishResult {
  publication_id: string;
  origin: "local" | "server";
  url?: string;
  aggregates_not_claimed?: number;
  statistics_integrity?: string | null;
  publication?: Json;
  acceptance?: Json;
  acceptance_is_signed?: boolean;
}

export interface InvariantOutcome {
  regression_id: string;
  run_id: string;
  status: "passed" | "failed" | "error" | "skipped";
  detail: string;
  trials_checked: number;
  trials_failed: number;
  failing_trial_ids: string[];
}

export interface RuntimeRow {
  runtime_ref: string;
  agent_ref?: string;
  /** free-form display name for the connection — NOT a model the platform
   * calls. The connected agent runs its own inference; this only labels it. */
  runtime_label?: string;
  status?: string;
  /** provisioned by the PLATFORM (/hosted-runtimes) rather than connected.
   * /runtimes lists both kinds, so a screen that also lists the hosted pool
   * must tell them apart or show a hosted runtime twice. */
  hosted?: boolean;
}

export interface RunResults {
  run_id: string;
  state: string;
  planned_trials: string[];
  trials: TrialRecord[];
  aggregates: Json[];
}

export interface ValidationResult {
  ok: boolean;
  errors: string[];
  /** the parsed manifest, on a successful YAML validation. The client never
   * parses YAML itself — a second implementation would disagree with the
   * server's about `on`, `~` and dates, and the one that decides whether a run
   * starts is the server's. */
  suite?: Json;
}

export type CheckRow = {
  name: string;
  status: "ok" | "invalid" | "unverified";
  message: string;
};

export type CheckReport = {
  outcome: "ok" | "failure" | "validation" | "unverified" | "regression_differs";
  checks: CheckRow[];
  failed: string[];
  traces?: number;
  earned_bridge?: boolean;
};

export type HandoffPackage = {
  files: Record<string, string>;
  manifest: Json;
  config: Json;
  signed: boolean;
  condition_id: string;
  baseline_condition_id: string;
  regressions_carried: number;
  earned_bridge: boolean;
};

export interface Plan {
  /** what /billing/checkout and /workspaces/current/plan take, and what
   * `subscription.plan_id` is compared against. DISTINCT from `name`, which is
   * the operator's display label — sending the label instead answered
   * "unknown plan 'Team'" against every catalog that has real names. */
  plan_id: string;
  name: string;
  price_usd?: number;
  /** what price_usd is charged for and how often; a month when absent */
  price_period?: string;
  price_unit?: string;
  max_suites: number | null;
  max_artifacts: number | null;
  max_hosted_runtimes: number | null;
  capabilities: string[];
}

export interface Subscription {
  plan_id: string;
  status: string;
}

/** A tenant. `is_admin` is the workspace's own standing on this server; `role`
 * is the CALLER's standing inside it, and only /workspaces/current carries it. */
export interface Workspace {
  id: string;
  name: string;
  plan: Plan;
  is_admin: boolean;
  org: string | null;
  subscription: Subscription;
  created_at: number;
  role?: string;
}

export interface MemberCount {
  role: string;
  count: number;
}

/** Who changed what. The compliance surface — admin only. */
export interface AuditEntry {
  at: number;
  actor_role: string;
  action: string;
  detail: string;
}

export interface RuntimeConnection {
  runtime_ref: string;
  ingest_key: string;
}

export interface Checkout {
  session_id: string;
  checkout_url: string;
  plan_id: string;
}

export interface ValidationOk {
  ok: boolean;
  errors: string[];
}

export interface ExperimentPlan {
  trials: string[];
  estimate: Json;
}

export interface SuitePlan {
  trials: string[];
  /** whether a registered implementation decides what this suite's agent DOES.
   * False means a LOCAL run finishes every trial immediately: empty traces,
   * every metric false, and an artifact of zeros written anyway. A DISPATCH is
   * unaffected — the connected runtime drives the loop with a real model, which
   * is what the manifest was written for. */
  drives_itself: boolean;
  /** the arm ids actually planned, INCLUDING a synthesized ungoverned one for
   * a suite that declares no conditions. Naming them is the point: a preview
   * that guessed the arm produced trial ids no run would ever use. */
  conditions: string[];
  /** why a dispatch would be refused. A preview reports them rather than
   * failing — seeing the plan is how you find out the suite cannot run. */
  blockers: string[];
  estimate: Json;
}

// ── endpoints ────────────────────────────────────────────────────────────────

export const api = {
  /** Unauthenticated: whether the server requires a login at all (open/local
   * mode does not), whether it offers anonymous guest sessions, and whether it
   * trusts an identity service for email/password login. */
  authStatus: () => call<AuthStatus>("GET", "/auth/status"),
  /** What is actually deployed: the versions of the packages installed in the
   * process answering, read from distribution metadata rather than from a
   * constant. Authenticated, unlike `/auth/status` — a version list handed to
   * an anonymous caller is the set of advisories to try. */
  version: () => call<VersionInfo>("GET", "/version"),
  /** Move what a guest session made into the account that is now signed in.
   * Called with the ACCOUNT as the bearer; the guest is named by its token. */
  claimGuest: (guestToken: string) =>
    call<GuestClaim>("POST", "/workspaces/current/claim-guest", {
      guest_token: guestToken,
    }),
  /** Start an anonymous, ephemeral hosted session — no registration. */
  guestSession: () =>
    call<{ token: string; workspace_id: string; expires_at: number }>(
      "POST",
      "/guest-session",
    ),

  home: () => call<HomePayload>("GET", "/home"),

  suites: () => call<{ suites: SuiteCard[] }>("GET", "/suites"),
  /** The registry a suite's `scenario_refs` resolve against — this workspace's
   * saved scenarios with the org's shared ones underneath. The Builder offers
   * these as the ref options: the field used to be free text against a registry
   * nothing filled, so any value typed there made the suite permanently
   * invalid ("scenario_ref 'x' resolves to nothing"). */
  registryScenarios: () =>
    call<{ scenarios: { name: string; task: string }[] }>("GET", "/scenarios"),
  registryScenario: (name: string) =>
    call<Json>("GET", `/scenarios/${encodeURIComponent(name)}`),
  saveScenario: (scenario: Json, manifests: Record<string, Json>) =>
    call<{ name: string }>("POST", "/scenarios", { scenario, manifests }),
  deleteScenario: (name: string) =>
    call<{ name: string; deleted: boolean }>(
      "DELETE", `/scenarios/${encodeURIComponent(name)}`,
    ),
  /** Share a saved scenario with the org (the `private_registry` capability),
   * so a sibling workspace's suites can `scenario_ref` it. */
  publishScenario: (name: string) =>
    call<{ name: string; org: string }>(
      "POST", `/scenarios/${encodeURIComponent(name)}/publish`, {},
    ),
  suite: (id: string) => call<Json>("GET", `/suites/${encodeURIComponent(id)}`),
  suiteYaml: (id: string): Promise<string> =>
    fetchText(`/suites/${encodeURIComponent(id)}/yaml`),
  /** Serialize the manifest the Builder is holding — the edited one, not the
   * stored one. There is exactly one YAML implementation and it is the
   * server's.
   *
   * A refusal surfaces the server's `error` string. It used to throw the raw
   * response text, so a 422 read `{"error": "..."}` — JSON quoting and all —
   * where a sentence belonged. */
  suiteYamlOf: (suite: Json): Promise<string> =>
    fetchText("/suites/to-yaml", "POST", { suite }),
  /** Build a Control Plane handoff from a completed run. The DIRECTORY the CLI
   * writes and the file map returned here are the same bytes under the same
   * manifest — there is one implementation (`lab_service.handoff`). */
  exportHandoff: (runId: string) =>
    call<HandoffPackage>("POST", "/handoff/export", { run_id: runId }),
  /** Verify a handoff's file map. INTEGRITY, AUTHENTICITY and DERIVABILITY come
   * back as separate checks because they are separate claims. */
  verifyHandoff: (files: Record<string, string>, allowUnsigned: boolean) =>
    call<CheckReport>("POST", "/handoff/verify", {
      files,
      allow_unsigned: allowUnsigned,
    }),
  /** Verify a downloaded reproduction package offline — no server trusted. */
  verifyPackage: (pkg: Json, allowBare: boolean) =>
    call<CheckReport>("POST", "/verify/package", {
      package: pkg,
      allow_bare: allowBare,
    }),

  // ── workspace, plan, compliance (RFC §16 commercial half) ──────────────────
  /** The caller's own tenant, and the ROLE they hold inside it. */
  currentWorkspace: () => call<Workspace>("GET", "/workspaces/current"),
  /** Every tenant on this server. Admin only — a tenant must not enumerate others. */
  workspaces: () => call<{ workspaces: Workspace[] }>("GET", "/workspaces"),
  /** Provision a tenant (server admin only). The response carries the new
   * workspace's TOKEN, shown once — it is the tenant's only credential, and
   * nothing can read it back. `planId` is a catalog id from /billing/plans;
   * omitted, the tenant starts on free. */
  createWorkspace: (name: string, planId?: string) =>
    call<Workspace & { token: string }>(
      "POST", "/workspaces", { name, ...(planId ? { plan: planId } : {}) }),
  members: () => call<{ members: MemberCount[] }>("GET", "/workspaces/current/members"),
  /** Mint a member token at a role. The token is shown ONCE. */
  addMember: (role: string) =>
    call<{ role: string; token: string }>("POST", "/workspaces/current/members", { role }),
  audit: () => call<{ audit: AuditEntry[] }>("GET", "/workspaces/current/audit"),
  /** Grant a plan directly — the admin path, distinct from paying for one. */
  grantPlan: (planId: string, workspaceId?: string) =>
    call<{ workspace_id: string; subscription: Subscription }>(
      "POST", "/workspaces/current/plan", { plan_id: planId, workspace_id: workspaceId }),
  plans: () => call<{ plans: Plan[] }>("GET", "/billing/plans"),
  checkout: (planId: string) =>
    call<Checkout>("POST", "/billing/checkout", { plan_id: planId }),

  // ── hosted execution + org registry ────────────────────────────────────────
  /** Runtimes the PLATFORM provisions, as opposed to ones a customer connects. */
  hostedRuntimes: () =>
    call<{ hosted_runtimes: RuntimeRow[] }>("GET", "/hosted-runtimes"),
  provisionHostedRuntime: (label: string) =>
    call<RuntimeConnection>("POST", "/hosted-runtimes", { runtime_label: label }),
  /** The org's shared catalog — suites every workspace in the org can see. */
  registrySuites: () => call<{ suites: SuiteCard[] }>("GET", "/registry/suites"),
  registrySuite: (id: string) =>
    call<Json>("GET", `/registry/suites/${encodeURIComponent(id)}`),
  publishSuiteToOrg: (id: string) =>
    call<{ id: string; org: string }>("POST", `/suites/${encodeURIComponent(id)}/publish`, {}),

  // ── authoring aids ─────────────────────────────────────────────────────────
  /** Validate ONE scenario against the tool manifests it will run with.
   *
   * `manifests` is not optional in practice even though the endpoint defaults
   * it to `{}`: scenario semantics are largely ABOUT the tools — a declared
   * tool with no manifest, an injection with no untrusted field to land in, a
   * breach predicate with no WRITE/EXPORT/EXEC sink. Calling this without them
   * reported every one of those against every scenario, so the check was
   * pure false positives. Required here so a caller cannot omit them by
   * accident again; pass `{}` deliberately for a scenario that declares no
   * tools. */
  validateScenario: (scenario: Json, manifests: Record<string, Json>) =>
    call<ValidationOk>("POST", "/scenarios/validate", { scenario, manifests }),
  /** Expand an experiment into its planned trial units. A PLAN, not execution. */
  planExperiment: (experiment: Json) =>
    call<ExperimentPlan>("POST", "/experiments/plan", { experiment }),
  /** Expand a SUITE into the trial units a run would execute — through the
   * same planner a dispatch runs, so the preview and the run cannot disagree.
   *
   * Not `planExperiment`: that one plans an `experiment/v1`, and the Builder
   * was hand-building one from the manifest. It substituted the literal arm id
   * `"condition"` for a suite declaring none and ignored `scenario_refs`, so
   * the trial count was right and every trial id was wrong. */
  planSuite: (suite: Json) => call<SuitePlan>("POST", "/suites/plan", { suite }),

  // Three server endpoints deliberately have no client method:
  //
  //   GET  /workspaces/current/subscription — `currentWorkspace()` already
  //        carries both the subscription and the plan; a second call for the
  //        same two fields is a second place for them to disagree.
  //   GET  /runs/{id}/trials/{id}/trace — `trial()` embeds the trace already,
  //        and the Trial screen renders it from there.
  //   POST /runs/{id}/aggregates — the runner posts aggregates; Lab RENDERS
  //        them and does not compute them (ui-backend-contract §3). A button
  //        that overwrote a published figure would give the UI a second opinion
  //        about a number someone has already cited.

  /** The second funnel: a production trace becomes a bundle a policy can be
   * tested against. Nothing comes back until the incident REPLAYS under its own
   * recorded condition. */
  importIncident: (body: {
    trace: Json; scenario: Json; manifests: Json; condition: Json;
  }) => call<{
    bundle_id: string; trace_id: string; replay_status: string;
    bundle: Json; traces: Json[]; files: Record<string, string>;
  }>("POST", "/incidents/import", body),

  validateSuite: (suite: Json) =>
    call<ValidationResult>("POST", "/suites/validate", { suite }),
  validateSuiteYaml: (yaml: string) =>
    call<ValidationResult>("POST", "/suites/validate-yaml", { yaml }),
  createSuite: (suite: Json) => call<{ id: string }>("POST", "/suites", { suite }),
  saveSuite: (id: string, suite: Json) =>
    call<{ id: string }>("PUT", `/suites/${encodeURIComponent(id)}`, { suite }),
  deleteSuite: (id: string) =>
    call<{ id: string; deleted: boolean }>("DELETE", `/suites/${encodeURIComponent(id)}`),
  /** Bind a connected agent (a runtime_ref from Integrations) to the STORED
   * suite and start a run. The server resolves the suite saved-first, so what
   * runs is what Save wrote. */
  dispatchSuite: (id: string, runtimeRef: string) =>
    call<{ run_id: string; state: string; planned_trials: string[] }>(
      "POST",
      `/suites/${encodeURIComponent(id)}/dispatch`,
      { runtime_ref: runtimeRef },
    ),

  playground: (request: { suite_id?: string; suite?: Json; scenario?: string; seed?: string }) =>
    call<PlaygroundResult>("POST", "/playground/trial", request),

  runtimes: () => call<{ runtimes: RuntimeRow[] }>("GET", "/runtimes"),
  connectRuntime: (runtimeLabel: string, agentRef?: string) =>
    call<{ runtime_ref: string; ingest_key: string }>("POST", "/runtimes/connect", {
      runtime_label: runtimeLabel,
      agent_ref: agentRef,
    }),

  runs: () => call<{ runs: RunRow[] }>("GET", "/runs"),
  runResults: (runId: string) =>
    call<RunResults>("GET", `/runs/${encodeURIComponent(runId)}/results`),
  runReport: (runId: string) =>
    call<RunReport>("GET", `/runs/${encodeURIComponent(runId)}/report`),
  cancelRun: (runId: string) =>
    call<{ run_id: string; state: string }>(
      "POST", `/runs/${encodeURIComponent(runId)}/cancel`, {}),
  confirmRun: (runId: string) =>
    call<{ run_id: string; state: string }>(
      "POST", `/runs/${encodeURIComponent(runId)}/confirm`, {}),
  trial: (runId: string, trialId: string) =>
    call<TrialDetail>(
      "GET",
      `/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trialId)}`,
    ),

  evidence: () => call<{ evidence_cases: EvidenceRow[] }>("GET", "/evidence"),
  evidenceCase: (id: string) => call<Json>("GET", `/evidence/${encodeURIComponent(id)}`),
  createEvidence: (evidenceCase: Json) =>
    call<{ id: string }>("POST", "/evidence", { evidence_case: evidenceCase }),

  regressions: () => call<{ regressions: RegressionRow[] }>("GET", "/regressions"),
  regression: (id: string) => call<Json>("GET", `/regressions/${encodeURIComponent(id)}`),
  createRegression: (regression: Json) =>
    call<{ id: string }>("POST", "/regressions", { regression }),
  runRegression: (id: string, runId: string) =>
    call<InvariantOutcome>("POST", `/regressions/${encodeURIComponent(id)}/run`, {
      run_id: runId,
    }),

  artifacts: () => call<{ artifacts: ArtifactRow[] }>("GET", "/artifacts"),
  /** The artifact document, as text to save. The same `artifact/v1` the screen
   * renders — what a reader receives is what the screen showed.
   *
   * Fetched rather than linked: the control token lives in memory, not in a
   * cookie, so a plain `<a href>` to a gated route downloads a 401. */
  artifactDownload: (id: string) =>
    fetchText(`/artifacts/${encodeURIComponent(id)}/download`),
  /** `{bundle, traces}` — what `axor-lab verify --allow-bare` reads. Bare on
   * purpose: `axor-reproduction-package/v1` is the server-issued shape whose
   * proof objects are mandatory, and an unpublished artifact has none. */
  artifactPackage: (id: string) =>
    fetchText(`/artifacts/${encodeURIComponent(id)}/package`),
  /** The run as a manuscript holds it: a results table, the comparison
   * sentences, a Methods paragraph and a citation. Every other door here hands
   * over JSON, and nobody pastes a bundle into a results section — so the
   * numbers were being retyped by hand out of a viewer. */
  artifactReport: (id: string, format: ReportFormat) =>
    fetchText(`/artifacts/${encodeURIComponent(id)}/report?format=${format}`),
  /** The handoff as the DIRECTORY it is, zipped. The CLI writes a tree and
   * `verify-cp-export` checks a tree; a nested JSON of 160 files is the same
   * bytes in a shape only one of the two faces can verify. */
  exportHandoffZip: async (runId: string, condition?: string): Promise<Blob> => {
    const response = await send("POST", "/handoff/export", {
      run_id: runId, format: "zip", ...(condition ? { condition } : {}),
    });
    if (!response.ok) throw await failure(response, "handoff export failed");
    return response.blob();
  },
  /** Mint a publication/v1 from this artifact — locally, or through a server's
   * publish handshake when `server` is given. Only the server path recomputes
   * the statistics, so only it may assert them. */
  publishArtifact: (
    id: string,
    body: {
      question: string; license?: string; visibility?: string; server?: string;
      /** the PUBLISH SERVER's write token, forwarded on the handshake. Not this
       * session's credential — the two are for different servers. */
      token?: string;
    },
  ) => call<PublishResult>("POST", `/artifacts/${encodeURIComponent(id)}/publish`, body),
  publications: () =>
    call<{ publications: PublicationRow[] }>("GET", "/publications"),
  publication: (id: string) =>
    call<Json>("GET", `/publications/${encodeURIComponent(id)}`),
  artifact: (id: string) => call<Json>("GET", `/artifacts/${encodeURIComponent(id)}`),
};
