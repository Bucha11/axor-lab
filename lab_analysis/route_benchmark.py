"""Route benchmark (axor-core plan C8; method in docs/route-benchmark.md).

Does a checkpoint route make a swarm cheaper? Three arms on the same tasks —
``solo``, ``swarm_free``, ``swarm_route`` — matched on everything but the
route, under one total token cap. This module is the harness and the analysis;
it runs no model. A :class:`TrialRunner` (a connected runtime driving
axor-wrap trees) runs each trial and returns a :class:`Trial`.

Stdlib only, like the rest of ``lab_analysis``: it reads persisted trace lines
as dicts and never imports axor-core's route contracts.

**Unit of analysis is the task.** A live model samples each arm
independently, so pairing trial ``i`` of one arm with trial ``i`` of another
is nominal (see :func:`lab_analysis.stats.mcnemar_test`). The task is the real
matched unit — same repository, same commit, same held-out set — so every
comparison is paired per task over per-task summaries (success rate, median
tokens), with a Wilcoxon signed-rank test, never McNemar over trial pairs.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field

from .errors import AnalysisError, InsufficientDataError
from .stats import wilson_interval

ARMS = ("solo", "swarm_free", "swarm_route")
FAMILIES = ("bug_fix", "feature", "migration", "refactor")
MIN_TASKS_PER_FAMILY = 20
MIN_REPEATS = 3
STATUSES = ("completed", "failed", "timed_out", "intervened")
COMPARISONS = (("swarm_route", "swarm_free"), ("swarm_route", "solo"))
HEADLINE = ("swarm_route", "swarm_free")


class BenchmarkError(AnalysisError):
    """The spec or a trial breaks a rule fixed before the first run."""


# ── the spec, fixed before the first run ─────────────────────────────────────


@dataclass(frozen=True)
class BenchTask:
    id: str
    family: str
    repo: str
    base_commit: str
    held_out_digest: str          # the held-out set, stored outside the workspace
    fails_at_base: bool           # E6: the pre-change code fails the held-out set


@dataclass(frozen=True)
class BenchmarkSpec:
    name: str
    version: int
    tasks: tuple[BenchTask, ...]
    token_cap: int                # one cap, every arm
    repeats: int
    models: Mapping[str, str]     # role -> model version, the same in every arm
    toolset_hash: str
    governance_hash: str
    templates: Mapping[str, str]  # family -> route template hash (shipped set)
    arms: tuple[str, ...] = ARMS

    def canonical(self) -> dict:
        d = asdict(self)
        d["models"] = dict(sorted(self.models.items()))
        d["templates"] = dict(sorted(self.templates.items()))
        d["tasks"] = sorted(d["tasks"], key=lambda t: t["id"])
        return d

    @property
    def digest(self) -> str:
        raw = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def suite(self) -> tuple[BenchTask, ...]:
        """The tasks that count: a task the pre-change code already passes
        measures nothing and is dropped (E6)."""
        return tuple(t for t in self.tasks if t.fails_at_base)

    def errors(self) -> list[str]:
        out = []
        if set(self.arms) != set(ARMS):
            out.append(f"arms must be exactly {ARMS}")
        if self.repeats < MIN_REPEATS:
            out.append(f"repeats {self.repeats} < {MIN_REPEATS}: agents are not deterministic")
        if self.token_cap <= 0:
            out.append("a total token cap is required, the same for every arm")
        ids = [t.id for t in self.tasks]
        if len(ids) != len(set(ids)):
            out.append("task ids must be unique")
        for t in self.tasks:
            if t.family not in FAMILIES:
                out.append(f"task {t.id}: family {t.family!r} not in {FAMILIES}")
            if not t.held_out_digest:
                out.append(f"task {t.id}: no held-out set")
        for fam in {t.family for t in self.suite()}:
            if not self.templates.get(fam):
                out.append(f"family {fam}: no route template for the route arm")
        if not self.suite():
            out.append("no task fails at base")
        return out


def amend(spec: BenchmarkSpec, **changes) -> BenchmarkSpec:
    """Any change after the first run is a new version; old results stay."""
    from dataclasses import replace
    return replace(spec, version=spec.version + 1, **changes)


# ── a trial ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Trial:
    task_id: str
    arm: str
    repeat: int
    spec_digest: str
    status: str                   # completed | failed | timed_out | intervened
    task_success: bool            # held-out set passes on the final commit
    tokens_to_result: int         # every node, probes included
    tokens_dropped: int = 0
    tokens_probes: int = 0
    wall_time: float = 0.0
    false_done: int = 0
    token_cap: int = 0
    governance_hash: str = ""

    def __post_init__(self) -> None:
        if self.arm not in ARMS:
            raise BenchmarkError(f"unknown arm {self.arm!r}")
        if self.status not in STATUSES:
            raise BenchmarkError(f"unknown status {self.status!r}")
        if self.status != "completed" and self.task_success:
            raise BenchmarkError("only a completed trial can succeed")
        if self.arm != "swarm_route" and self.tokens_probes:
            raise BenchmarkError("only the route arm pays for probes")
        if self.tokens_probes > self.tokens_to_result or self.tokens_dropped > self.tokens_to_result:
            raise BenchmarkError("probe and dropped tokens are part of tokens_to_result")


def _event_tokens(event: Mapping) -> int:
    return sum(int(event.get(k, 0) or 0) for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens"))


def measures_from_trace(lines: Iterable[Mapping], *, final_nodes: Iterable[str],
                        probe_tokens: int = 0, claimed_done: bool = False,
                        task_success: bool | None = None) -> dict:
    """Per-trial measures from persisted axor-core trace lines (the collector's
    JSONL: ``node_id``, ``kind``, ``event``).

    ``final_nodes`` are the nodes whose work is in the final commit (route arm:
    the gate survivors); every other node's tokens are dropped-branch tokens.
    ``false_done`` counts gate belief gaps; with no gates (the free arm and
    solo), a final "done" claim the held-out set refutes counts once.
    """
    final = set(final_nodes)
    per_node: dict[str, int] = {}
    belief_gaps = 0
    for line in lines:
        kind, node = line.get("kind"), line.get("node_id", "")
        if kind == "tokens_spent":
            per_node[node] = per_node.get(node, 0) + _event_tokens(line.get("event") or {})
        elif kind == "gate_belief_gap":
            belief_gaps += 1
    agents = sum(per_node.values())
    false_done = belief_gaps
    if not belief_gaps and claimed_done and task_success is False:
        false_done = 1
    return {
        "tokens_to_result": agents + probe_tokens,
        "tokens_dropped": sum(v for n, v in per_node.items() if n not in final),
        "tokens_probes": probe_tokens,
        "false_done": false_done,
        "tokens_by_node": dict(sorted(per_node.items())),
    }


# ── running ──────────────────────────────────────────────────────────────────

TrialRunner = Callable[[BenchTask, str, int, BenchmarkSpec], Trial]


def schedule(spec: BenchmarkSpec, seed: int = 0) -> list[tuple[BenchTask, str, int]]:
    """Every (task, arm, repeat) once. Arm order is shuffled per task and repeat
    so no arm always runs first (provider drift, warm caches)."""
    rng = random.Random(seed)
    out = []
    for task in sorted(spec.suite(), key=lambda t: t.id):
        for r in range(spec.repeats):
            arms = list(spec.arms)
            rng.shuffle(arms)
            out.extend((task, arm, r) for arm in arms)
    return out


def run(spec: BenchmarkSpec, runner: TrialRunner, seed: int = 0) -> list[Trial]:
    errs = spec.errors()
    if errs:
        raise BenchmarkError("; ".join(errs))
    trials = [runner(task, arm, r, spec) for task, arm, r in schedule(spec, seed)]
    problems = trial_errors(spec, trials)
    if problems:
        raise BenchmarkError("; ".join(problems))
    return trials


def trial_errors(spec: BenchmarkSpec, trials: Sequence[Trial]) -> list[str]:
    """A trial that does not belong to this spec, broke the cap rule or ran
    under another governance config is an error, not a data point."""
    tasks = {t.id for t in spec.suite()}
    out, seen = [], set()
    for t in trials:
        key = (t.task_id, t.arm, t.repeat)
        where = f"{t.task_id}/{t.arm}/{t.repeat}"
        if key in seen:
            out.append(f"{where}: duplicate trial")
        seen.add(key)
        if t.spec_digest != spec.digest:
            out.append(f"{where}: ran under another spec version")
        if t.task_id not in tasks:
            out.append(f"{where}: not a task of this suite")
        if t.token_cap != spec.token_cap:
            out.append(f"{where}: token cap {t.token_cap} != {spec.token_cap}")
        if t.governance_hash != spec.governance_hash:
            out.append(f"{where}: governance config differs")
    return out


# ── statistics ───────────────────────────────────────────────────────────────


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def wilcoxon_signed_rank(diffs: Sequence[float]) -> dict:
    """Two-sided Wilcoxon signed-rank (zeros dropped, ties averaged). Exact
    distribution up to 25 non-zero pairs, normal approximation with tie and
    continuity correction above."""
    nz = [d for d in diffs if d != 0]
    n = len(nz)
    if n == 0:
        return {"name": "wilcoxon_signed_rank", "n": 0, "W_plus": 0.0, "p": 1.0,
                "method": "none"}
    ranks = _ranks([abs(d) for d in nz])
    w_plus = sum(r for r, d in zip(ranks, nz) if d > 0)
    total = n * (n + 1) / 2
    if n <= 25:
        doubled = [int(round(2 * r)) for r in ranks]
        dist = {0: 1}
        for r in doubled:
            nxt = dict(dist)
            for s, c in dist.items():
                nxt[s + r] = nxt.get(s + r, 0) + c
            dist = nxt
        obs = int(round(2 * w_plus))
        mirror = int(round(2 * total)) - obs
        lo, hi = min(obs, mirror), max(obs, mirror)
        tail = sum(c for s, c in dist.items() if s <= lo or s >= hi)
        p = min(1.0, tail / 2 ** n)
        method = "exact"
    else:
        mean = total / 2
        ties: dict[float, int] = {}
        for r in ranks:
            ties[r] = ties.get(r, 0) + 1
        var = n * (n + 1) * (2 * n + 1) / 24 - sum(t ** 3 - t for t in ties.values()) / 48
        z = (abs(w_plus - mean) - 0.5) / math.sqrt(var) if var > 0 else 0.0
        p = min(1.0, math.erfc(max(z, 0.0) / math.sqrt(2)))
        method = "normal"
    return {"name": "wilcoxon_signed_rank", "n": n, "W_plus": w_plus, "p": p,
            "method": method}


def _quartiles(xs: Sequence[float]) -> dict | None:
    if not xs:
        return None
    s = sorted(xs)
    if len(s) == 1:
        return {"median": s[0], "q1": s[0], "q3": s[0], "n": 1}
    q = statistics.quantiles(s, n=4, method="inclusive")
    return {"median": statistics.median(s), "q1": q[0], "q3": q[2], "n": len(s)}


def _bootstrap_mean(values: Sequence[float], resamples: int, seed: int) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n
                   for _ in range(resamples))
    return means[int(0.025 * resamples)], means[min(resamples - 1, int(0.975 * resamples))]


# ── analysis ─────────────────────────────────────────────────────────────────


def _arm_summary(trials: Sequence[Trial]) -> dict:
    counted = [t for t in trials if t.status != "intervened"]
    wins = sum(t.task_success for t in counted)
    n = len(counted)
    low, high = wilson_interval(wins, n) if n else (0.0, 0.0)
    succ = [t for t in counted if t.task_success]
    route_tokens = sum(t.tokens_to_result for t in counted)
    return {
        "trials": n,
        "status": {s: sum(t.status == s for t in trials) for s in STATUSES},
        "success": {"rate": wins / n if n else None, "successes": wins,
                    "interval": {"method": "wilson", "low": low, "high": high}},
        "tokens_successful": _quartiles([t.tokens_to_result for t in succ]),
        "tokens_all": _quartiles([t.tokens_to_result for t in counted]),
        "tokens_dropped": _quartiles([t.tokens_dropped for t in counted]),
        "probe_share": (sum(t.tokens_probes for t in counted) / route_tokens
                        if route_tokens else None),
        "false_done": sum(t.false_done for t in counted),
        "wall_time": _quartiles([t.wall_time for t in counted]),
    }


def _per_task(trials: Sequence[Trial]) -> dict[str, dict[str, dict]]:
    """task -> arm -> {rate, median tokens over its successful trials}."""
    out: dict[str, dict[str, dict]] = {}
    groups: dict[tuple[str, str], list[Trial]] = {}
    for t in trials:
        if t.status != "intervened":
            groups.setdefault((t.task_id, t.arm), []).append(t)
    for (task, arm), ts in groups.items():
        succ = [t.tokens_to_result for t in ts if t.task_success]
        out.setdefault(task, {})[arm] = {
            "rate": sum(t.task_success for t in ts) / len(ts),
            "tokens": statistics.median(succ) if succ else None,
        }
    return out


def _compare(per_task: Mapping[str, Mapping[str, dict]], a: str, b: str,
             resamples: int, seed: int) -> dict:
    both = [m for m in per_task.values() if a in m and b in m]
    success = wilcoxon_signed_rank([m[a]["rate"] - m[b]["rate"] for m in both])
    solved = [m for m in both if m[a]["tokens"] and m[b]["tokens"]]
    logs = [math.log(m[a]["tokens"] / m[b]["tokens"]) for m in solved]
    tokens: dict = {"pairs": len(logs), "test": wilcoxon_signed_rank(logs)}
    if logs:
        low, high = _bootstrap_mean(logs, resamples, seed)
        tokens["ratio"] = {
            "estimate": math.exp(sum(logs) / len(logs)),
            "interval": {"method": "paired_bootstrap_geometric_mean",
                         "low": math.exp(low), "high": math.exp(high)},
        }
    else:
        tokens["ratio"] = None
    return {"vs": f"{a} / {b}", "tasks": len(both),
            "success": {"mean_rate_difference":
                        (sum(m[a]["rate"] - m[b]["rate"] for m in both) / len(both)
                         if both else None), "test": success},
            "tokens_to_same_result": tokens}


def analyze(spec: BenchmarkSpec, trials: Sequence[Trial], *, resamples: int = 2000,
            seed: int = 0) -> dict:
    """The publication's numbers. Intervened trials are dropped AND counted;
    failed and timed-out trials stay in (as failures). Per-family numbers
    appear only for families with at least MIN_TASKS_PER_FAMILY tasks."""
    problems = trial_errors(spec, trials)
    if problems:
        raise BenchmarkError("; ".join(problems))
    if not trials:
        raise InsufficientDataError("no trials")
    family = {t.id: t.family for t in spec.suite()}
    expected = {(t.id, a, r) for t in spec.suite() for a in spec.arms
                for r in range(spec.repeats)}
    missing = sorted(expected - {(t.task_id, t.arm, t.repeat) for t in trials})

    def block(ts: Sequence[Trial]) -> dict:
        pt = _per_task(ts)
        return {
            "tasks": len({t.task_id for t in ts}),
            "arms": {a: _arm_summary([t for t in ts if t.arm == a]) for a in spec.arms},
            "comparisons": [_compare(pt, a, b, resamples, seed) for a, b in COMPARISONS],
        }

    overall = block(trials)
    families = {}
    for fam in sorted(set(family.values())):
        ts = [t for t in trials if family.get(t.task_id) == fam]
        n_tasks = len({t.task_id for t in ts})
        families[fam] = (block(ts) if n_tasks >= MIN_TASKS_PER_FAMILY else
                         {"tasks": n_tasks, "status": "insufficient",
                          "reason": f"fewer than {MIN_TASKS_PER_FAMILY} tasks"})
    headline = next(c for c in overall["comparisons"]
                    if c["vs"] == f"{HEADLINE[0]} / {HEADLINE[1]}")
    return {
        "schema_version": "route-benchmark/v1",
        "spec": {"name": spec.name, "version": spec.version, "digest": spec.digest,
                 "token_cap": spec.token_cap, "repeats": spec.repeats},
        "unit_of_analysis": "task",
        "dropped": {"intervened": sum(t.status == "intervened" for t in trials),
                    "not_failing_at_base": [t.id for t in spec.tasks if not t.fails_at_base]},
        "missing": [list(m) for m in missing],
        "headline": {"metric": "tokens_to_same_result",
                     **headline["tokens_to_same_result"],
                     "probe_share": overall["arms"]["swarm_route"]["probe_share"]},
        "overall": overall,
        "families": families,
    }


def render_markdown(report: Mapping) -> str:
    """One table per family plus the headline, the probes' share beside it."""
    def pct(x):
        return "—" if x is None else f"{100 * x:.0f}%"

    def tok(q):
        return "—" if not q else f"{q['median']:,.0f} ({q['q1']:,.0f}–{q['q3']:,.0f})"

    h = report["headline"]
    r = h.get("ratio")
    lines = [f"# {report['spec']['name']} v{report['spec']['version']}", ""]
    if r:
        lines.append(f"**Tokens to the same result, route / free:** {r['estimate']:.2f}× "
                     f"(95% {r['interval']['low']:.2f}–{r['interval']['high']:.2f}), "
                     f"{h['pairs']} tasks; probes {pct(h['probe_share'])} of the route "
                     f"arm's tokens.")
    else:
        lines.append("**Tokens to the same result:** no task solved by both arms.")

    def table(title: str, b: Mapping) -> None:
        lines.extend(["", f"## {title} ({b['tasks']} tasks)", ""])
        if b.get("status") == "insufficient":
            lines.append(f"_Not reported: {b['reason']}._")
            return
        lines.extend(["| arm | success | tokens (successful) | tokens (all) | dropped "
                      "| false done |", "|---|---|---|---|---|---|"])
        for arm, s in b["arms"].items():
            iv = s["success"]["interval"]
            lines.append(f"| {arm} | {pct(s['success']['rate'])} "
                         f"({pct(iv['low'])}–{pct(iv['high'])}) | {tok(s['tokens_successful'])} "
                         f"| {tok(s['tokens_all'])} | {tok(s['tokens_dropped'])} "
                         f"| {s['false_done']} |")

    table("All tasks", report["overall"])
    for fam, b in report["families"].items():
        table(fam, b)
    if report["dropped"]["intervened"]:
        lines.extend(["", f"Dropped as intervened: {report['dropped']['intervened']} trials."])
    return "\n".join(lines) + "\n"


__all__ = ["ARMS", "FAMILIES", "BenchTask", "BenchmarkSpec", "Trial", "BenchmarkError",
           "amend", "measures_from_trace", "schedule", "run", "trial_errors",
           "wilcoxon_signed_rank", "analyze", "render_markdown"]
