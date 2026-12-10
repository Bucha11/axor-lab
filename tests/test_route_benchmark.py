"""C8: the route benchmark harness — spec rules, measures from a trace, and
the paired-per-task analysis. No model runs here; trials are synthetic."""
from __future__ import annotations

import itertools
import random

import pytest

from lab_analysis.route_benchmark import (
    MIN_TASKS_PER_FAMILY, BenchmarkError, BenchmarkSpec, BenchTask, Trial, _ranks,
    amend, analyze, measures_from_trace, render_markdown, run, schedule,
    wilcoxon_signed_rank,
)


def _spec(n_tasks: int = 4, family: str = "bug_fix", **kw) -> BenchmarkSpec:
    tasks = tuple(BenchTask(f"t{i}", family, "repo", "c0", f"h{i}", True)
                  for i in range(n_tasks))
    base = dict(name="route-bench", version=1, tasks=tasks, token_cap=1_000_000,
                repeats=3, models={"lead": "m1", "worker": "m1"}, toolset_hash="ts",
                governance_hash="gov", templates={"bug_fix": "tpl1", "feature": "tpl2"})
    base.update(kw)
    return BenchmarkSpec(**base)


def _trial(spec, task, arm, r, ok=True, tokens=100, **kw) -> Trial:
    return Trial(task, arm, r, spec.digest, kw.pop("status", "completed"), ok, tokens,
                 token_cap=spec.token_cap, governance_hash=spec.governance_hash, **kw)


COST = {"solo": 100, "swarm_free": 400, "swarm_route": 250}


def _runner(cost=COST, fail=()):
    def go(task, arm, r, spec):
        ok = (task.id, arm) not in fail
        probes = 20 if arm == "swarm_route" else 0
        return _trial(spec, task.id, arm, r, ok, cost[arm] + r, tokens_probes=probes)
    return go


# ── spec ─────────────────────────────────────────────────────────────────────


def test_spec_rules():
    assert _spec().errors() == []
    errs = _spec(repeats=1, token_cap=0, templates={}).errors()
    assert any("repeats" in e for e in errs) and any("cap" in e for e in errs)
    assert any("route template" in e for e in errs)


def test_a_task_that_passes_at_base_is_dropped():
    spec = _spec()
    spec = BenchmarkSpec(**{**spec.__dict__, "tasks": spec.tasks + (
        BenchTask("easy", "bug_fix", "repo", "c0", "h", False),)})
    assert "easy" not in {t.id for t in spec.suite()}
    trials = run(spec, _runner())
    assert analyze(spec, trials, resamples=200)["dropped"]["not_failing_at_base"] == ["easy"]


def test_any_change_is_a_new_version_with_a_new_digest():
    spec = _spec()
    new = amend(spec, token_cap=2_000_000)
    assert new.version == 2 and new.digest != spec.digest
    # a trial from v1 is not a data point of v2
    with pytest.raises(BenchmarkError, match="another spec version"):
        analyze(new, run(spec, _runner()))


def test_schedule_covers_every_cell_and_shuffles_arm_order():
    spec = _spec(n_tasks=10)
    cells = schedule(spec, seed=3)
    assert len(cells) == 10 * 3 * 3 and len(set((t.id, a, r) for t, a, r in cells)) == 90
    firsts = {cells[i][1] for i in range(0, 90, 3)}
    assert len(firsts) > 1


def test_trials_must_share_cap_and_governance():
    spec = _spec()

    def cheat(task, arm, r, s):
        t = _runner()(task, arm, r, s)
        return Trial(**{**t.__dict__, "token_cap": 5}) if arm == "swarm_route" else t
    with pytest.raises(BenchmarkError, match="token cap"):
        run(spec, cheat)


def test_trial_invariants():
    spec = _spec()
    with pytest.raises(BenchmarkError):
        _trial(spec, "t0", "solo", 0, tokens_probes=5)      # only route pays probes
    with pytest.raises(BenchmarkError):
        _trial(spec, "t0", "solo", 0, ok=True, status="timed_out")


# ── measures ─────────────────────────────────────────────────────────────────


def test_measures_from_trace_lines():
    lines = [
        {"node_id": "lead", "kind": "tokens_spent", "event": {"input_tokens": 100, "output_tokens": 50}},
        {"node_id": "w1", "kind": "tokens_spent", "event": {"input_tokens": 300, "output_tokens": 30}},
        {"node_id": "w2", "kind": "tokens_spent", "event": {"input_tokens": 200, "output_tokens": 20,
                                                            "cache_read_input_tokens": 80}},
        {"node_id": "w2", "kind": "gate_belief_gap", "event": {}},
    ]
    m = measures_from_trace(lines, final_nodes=["lead", "w1"], probe_tokens=40)
    assert m["tokens_to_result"] == 150 + 330 + 300 + 40
    assert m["tokens_dropped"] == 300 and m["false_done"] == 1


def test_free_arm_false_done_is_its_refuted_final_claim():
    m = measures_from_trace([], final_nodes=[], claimed_done=True, task_success=False)
    assert m["false_done"] == 1


# ── statistics ───────────────────────────────────────────────────────────────


def test_wilcoxon_exact_matches_brute_force_with_ties():
    d = [0.5, 0.5, -0.5, 1.0, 1.0, -2.0, 3.0, 0.5]
    r = _ranks([abs(x) for x in d])
    obs, tot = sum(x for x, y in zip(r, d) if y > 0), sum(r)
    count = sum(abs(sum(x for x, b in zip(r, s) if b) - tot / 2) >= abs(obs - tot / 2) - 1e-9
                for s in itertools.product([0, 1], repeat=len(d)))
    assert wilcoxon_signed_rank(d)["p"] == pytest.approx(count / 2 ** len(d))


def test_wilcoxon_known_values():
    # all 6 positive, no ties: p = 2 / 2**6
    assert wilcoxon_signed_rank([1, 2, 3, 4, 5, 6])["p"] == pytest.approx(2 / 64)
    assert wilcoxon_signed_rank([0, 0])["p"] == 1.0
    big = wilcoxon_signed_rank([random.Random(i).gauss(1, 1) for i in range(60)])
    assert big["method"] == "normal" and big["p"] < 0.001


# ── analysis ─────────────────────────────────────────────────────────────────


def test_headline_is_tokens_to_the_same_result_with_an_interval():
    spec = _spec(n_tasks=6)
    rep = analyze(spec, run(spec, _runner()), resamples=300)
    h = rep["headline"]
    assert rep["unit_of_analysis"] == "task" and h["pairs"] == 6
    assert h["ratio"]["estimate"] == pytest.approx(251 / 401, rel=1e-6)
    assert h["ratio"]["interval"]["low"] <= h["ratio"]["estimate"] <= h["ratio"]["interval"]["high"]
    assert h["probe_share"] == pytest.approx(20 * 18 / sum(250 + r for r in range(3)) / 6)


def test_a_cheap_arm_that_fails_more_is_not_called_cheaper():
    spec = _spec(n_tasks=6)
    fail = {(f"t{i}", "swarm_route") for i in range(4)}
    rep = analyze(spec, run(spec, _runner(fail=fail)), resamples=200)
    route = rep["overall"]["arms"]["swarm_route"]
    assert route["success"]["rate"] == pytest.approx(2 / 6)
    assert rep["headline"]["pairs"] == 2      # only tasks both arms solved
    assert route["tokens_all"]["n"] == 18 and route["tokens_successful"]["n"] == 6


def test_intervened_trials_are_dropped_and_counted_failures_kept():
    spec = _spec(n_tasks=4)
    trials = run(spec, _runner())
    trials[0] = Trial(**{**trials[0].__dict__, "status": "intervened", "task_success": False})
    trials[1] = Trial(**{**trials[1].__dict__, "status": "timed_out", "task_success": False})
    rep = analyze(spec, trials, resamples=100)
    assert rep["dropped"]["intervened"] == 1
    total = sum(a["trials"] for a in rep["overall"]["arms"].values())
    assert total == 4 * 3 * 3 - 1


def test_small_families_get_no_numbers():
    spec = _spec(n_tasks=4)
    rep = analyze(spec, run(spec, _runner()), resamples=100)
    assert rep["families"]["bug_fix"]["status"] == "insufficient"
    big = _spec(n_tasks=MIN_TASKS_PER_FAMILY)
    rep = analyze(big, run(big, _runner()), resamples=100)
    assert "arms" in rep["families"]["bug_fix"]


def test_missing_cells_are_reported():
    spec = _spec(n_tasks=2)
    trials = run(spec, _runner())[:-1]
    assert len(analyze(spec, trials, resamples=50)["missing"]) == 1


def test_markdown_shows_the_probes_price_next_to_the_saving():
    spec = _spec(n_tasks=3)
    md = render_markdown(analyze(spec, run(spec, _runner()), resamples=100))
    assert "route / free" in md and "probes" in md and "| swarm_route |" in md
    assert "Not reported" in md
