---
id: status
order: 10
group: about
situation: see what a campaign is doing now, from `scut status --json`
summary: effective task states, arms, the backlog, and what to report to the user
---
# What a campaign is doing now

`scut status --json` says what is happening now, next to the recorded `counts` (which keep
their meaning): `effective` counts tasks as `pending`, `interrupted`, `queued`, `running`,
`done`, `failed`, `killed`, `missing` or `aborted` (`submitted` if Slurm was not asked).

- **`missing`** is submitted, gone from the queue, with no outcome: Slurm killed it
  (`missing` counts the kinds: `timeout`, `oom`, `node_fail`, `cancelled`, `unknown`).
  Report missing tasks to the user; scut cannot requeue them yet.
- **`done` with `oom`**: `effective.done` still counts it. `oom` (a count, beside `effective`)
  is the tasks that exited 0 although Slurm ended a step of their job `OUT_OF_MEMORY`: the OOM
  killer took a child of the program. Their products exist and may be incomplete; tell the
  user which (`postprocess/<N>/slurm_steps.json` lists them) and let them decide. Do not
  rerun them on your own.
- **`aborted`** is a task `scut abort` gave up on (`scut agent-help run`). The campaign is
  not resumed: the fix is a new `scut build`.
- `arms` gives each arm's counts, and `arm_imbalance` is true when their completion
  differs by more than 10 points.
- `backlog` (`not_submitted`, `quota`, `in_use`, `free`) says whether another
  `scut submit` would submit anything.

This asks `squeue` and `sacct` once each; `--no-slurm` skips them. A campaign that has
ended is read from its `postprocess/<n>/summary.json` (two reads, not one per task); until
then, each task's `outcome.json` is read once it has settled. Never `--watch` or `scut view`
(both are for people at a terminal, and redraw on a timer).
