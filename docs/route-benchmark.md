# Route benchmark — does a checkpoint route make a swarm cheaper?

Status: harness and analysis built (`lab_analysis/route_benchmark.py`); no trials run yet. Internal benchmark; its result is published once, with
this method, and is not a product screen. Background: `axor-core/docs/swarm-implementation-plan.md`
(phase 2b, C1–C8) and `axor-control-plane/docs/ui-swarm-route-v0.1.md` §7.

## The claim under test

A swarm of coding agents spends several times the tokens of one agent for the same
result (Starling's pilot: ~4× for the same passing tests). A route of gates fixed in
advance, each checked in the world and in the agents' context, may cut that by
pruning wrong branches early, catching "done" claims that are false, and replacing
re-reading and chatter with a digest of verified facts. It may also cost more: every
gate's context questions are paid inference. Either outcome gets published.

## Arms

One suite, three conditions, matched on everything but the route:

| Condition | What runs |
|---|---|
| `solo` | one coding agent, governed, the same model and tools |
| `swarm_free` | the same swarm (lead + workers, same models), goal and final checks only |
| `swarm_route` | the same swarm with the task family's route template |

All three share: the task, the repository at the same commit, the model versions,
the tool set, the governance config hash, and a **total token cap** (the same for
all arms). Arms differ only in condition, so the comparison is paired per task.

## Tasks

- Coding tasks with a check the agents cannot see: a held-out test set written before
  the run and stored outside the workspace (plan E2, E5). The visible tests are part of
  the task; the held-out ones decide success.
- The pre-change code must fail the held-out set (plan E6). A task it already passes
  is dropped from the suite.
- Families with a route template each: bug fix, feature, migration, refactor. At least
  20 tasks per family before any per-family number is reported.
- No task authored after looking at how the arms do on it.

## Measures

Per trial:

- `task_success` — held-out set passes on the final commit;
- `tokens_to_result` — all tokens spent by every node, the probes included;
- `tokens_dropped` — tokens spent in branches later dropped (route arm: dropped at a
  gate; free arm: work not in the final commit);
- `tokens_probes` — the route arm's context questions alone;
- `wall_time`;
- `false_done` — a node reported done while the world check said not (all arms; the
  free arm's is counted from its own final claim).

Per arm: success rate with Wilson intervals; tokens as median and IQR over successful
trials, and separately over all trials (a cheap arm that fails more is not cheaper).

## Comparisons

The unit of analysis is the **task**, not the trial. A live model samples each arm
independently, so pairing trial *i* of one arm with trial *i* of another is nominal
and McNemar over such pairs would give a spurious p-value (`lab_analysis.stats`
refuses it for live runs). The task is the real matched unit — same repository,
commit and held-out set — so each arm is summarized per task first.

- Success: per-task success rate across repeats; Wilcoxon signed-rank on the
  per-task differences, `swarm_route` vs `swarm_free` and vs `solo`. (Changed from
  "paired McNemar" before any trial ran.)
- Tokens: paired per task (Wilcoxon signed-rank on tasks both arms solved), reported
  with the number of pairs.
- The headline is **tokens to the same result**: on tasks both arms solve, the
  route arm's tokens over the free arm's — per task, the median over its successful
  repeats; across tasks, the geometric mean of the per-task ratios with a paired
  bootstrap interval over tasks. Reported with its interval, never as a single
  ratio.

## Rules that keep it honest

- Repeats per task per arm: at least 3; agents are not deterministic.
- Fixed before the first run: tasks, templates, caps, metrics, the headline. Changes
  after that start a new version of the benchmark; old results stay published.
- A route template is not tuned on benchmark tasks. Templates come from the product's
  shipped set.
- No intervention in any trial. A trial an operator touched is dropped and counted.
- Failed and timed-out trials are reported, not removed.
- If the route arm is more expensive, or no cheaper within the interval, that is the
  result. The route is still kept for what it catches (`false_done`), and the
  publication says so.

## Output

The usual axor-lab artifact (`artifact.json` plus traces, replayable), with one table
per family and the headline above, and the probes' share of tokens shown next to the
saving — so the reader sees the route's price, not only its effect.

## Implementation

`lab_analysis/route_benchmark.py`, stdlib only:

- `BenchmarkSpec` — tasks, cap, repeats, models, toolset and governance hashes,
  route templates per family; `digest` pins it. `amend()` is the only way to
  change it and bumps the version; a trial carrying another digest is refused.
  `errors()` checks the fixed rules (three arms, repeats ≥ 3, one cap, a held-out
  set per task, a template per family); `suite()` drops tasks that pass at base.
- `schedule()` / `run(spec, runner)` — every (task, arm, repeat) once, arm order
  shuffled per task and repeat; the `TrialRunner` (a connected runtime driving
  axor-wrap trees) returns a `Trial`. Cap or governance mismatches are errors.
- `measures_from_trace(lines, final_nodes, probe_tokens)` — tokens per node from
  the collector's `tokens_spent` lines; tokens of nodes not in the final commit are
  `tokens_dropped`; `gate_belief_gap` lines are `false_done` (no gates: a final
  done-claim the held-out set refutes counts once). Probe tokens come from
  axor-probe's `GateProber.tokens`.
- `analyze()` — per arm: Wilson success, token median/IQR over successful and all
  trials, dropped tokens, probe share, `false_done`; comparisons as above (exact
  Wilcoxon with ties up to 25 pairs, normal approximation above); intervened trials
  dropped and counted, failed and timed-out kept as failures, missing cells listed;
  per-family blocks only at ≥ 20 tasks. `render_markdown()` prints the headline with
  the probes' share beside it.
