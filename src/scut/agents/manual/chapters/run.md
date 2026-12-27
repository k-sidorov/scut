---
id: run
order: 1
group: about
situation: run, schedule, follow or cancel a campaign
summary: where tasks run, local and scheduled runs, schedule states, Slurm arrays, cancelling, aborting
---
# Running a campaign

## Where tasks run

A machine with Slurm (`sbatch` on PATH) runs tasks only through `scut submit`; one
without runs them only through `scut submit --local`; `scut --help` says which this
machine is. The other is refused, and the `remedy` says what to do. Do not look for a way around it: on a cluster, smoke-test by
building over a tiny glob and submitting that, never with a local run on the login node.

On a cluster you have not used scut on before, run `scut doctor --json` once first: it
reports what scut infers about the machine (wrapper `python3`, submit quota and the QOS it
came from, `MaxArraySize`, `KillWait` and the rest of what Slurm does at the time limit,
partitions and node features, the user's accounts) and changes
nothing. Show the user any `warn` or `unknown` finding, with its `remedy` if it has one
(`scut doctor --todo --json` lists just those with one), before submitting, in particular a `running at once` warning: a default account
(DelftBlue's `innovation` runs 1 task at a time) makes a campaign crawl, and only the user
can request a better one. Do not set
`[slurm] qos` to a QOS that requires a reservation.

On a cluster you are a guest on a shared machine whose staff watch how it is used:

- Start nothing that keeps running on the login node: no servers, no `watch`, no
  `sleep` loops. Check progress with one `scut status --json` when the user asks or a
  session starts, not on a timer, and do not poll `squeue`. `scut agent-help status` says
  what it reports.
- Many small reads and writes on `/home` or `/scratch` slow the machine for everyone.
  If a program writes a lot of temporary files, point it at node-local `/tmp`.
- Compute nodes have no network: a program that downloads anything as it starts fails
  there.
- If HPC staff ask the user about their jobs, help answer with facts (`scut nodes`,
  `scut status`, the run dirs). Never change how jobs are submitted to avoid notice.

## Running here, now or later

```
scut submit --local [TASKS] --json [--jobs N] [--until WHEN]            # now
scut submit --local [TASKS] --json --at WHEN [--until WHEN] [--jobs N]  # later
```

- `WHEN` can be `+30s`, `+90m`, `+2h`, `+1d`, `HH:MM`, or ISO-8601. When scheduling,
  a relative or `HH:MM` `--until` counts from `--at`.
- Add `--dry-run` to see the resolved times and the systemd units without changing
  anything.
- A scheduled run that cannot start within `--grace` (default 15m) of `--at` is
  **skipped**, not run late. That happens if the machine was off or asleep. Pass
  `--catch-up` only if the user explicitly wants it run late.
- Use `scut doctor --json` and the user's wishes to pick `--jobs`, not the maximum. A scheduled
  run usually happens while nobody is watching.
- If `--jobs` exceeds the physical cores, tell the user; reduce it for timing runs.
  Otherwise the warning is informational.
- For non-timing work (preprocessing, smoke tests) on a busy machine, use
  `--nice 10` or higher and tell the user. For timing runs, omit `--nice`, use
  `--at` when idle, and warn that other work distorts results. If unsure, ask.
  Never use negative niceness, sudo or renice.
- Do not schedule overlapping runs of one tasks.json: the second records `locked`.

## Checking on it

`scut schedule list --json` returns `{"schedules": [...]}`. Each entry has `id`,
`state`, `scheduled_for`, `tasks_path`, task `counts`, the `outcome` record and
ready-made `next` commands. `state` is one of:

| state         | meaning                                                         | what to do                                    |
| ------------- | --------------------------------------------------------------- | --------------------------------------------- |
| `scheduled`   | waiting for its time                                            | nothing                                       |
| `running`     | started, not finished                                           | wait; read `log` for progress                 |
| `done`        | every task it ran exited 0                                      | report; `scut status TASKS`                   |
| `failed`      | it finished, some tasks exited non-zero                         | inspect those run dirs' `stderr`; report      |
| `missed`      | its time passed and it never started (machine off, asleep, late) | ask the user, then reschedule                 |
| `interrupted` | stopped by `--until` or a signal; cut-off tasks are `pending` again | reschedule to finish the rest              |
| `halted`      | a dependency changed while it ran; the campaign is halted       | see "Halted campaigns"; report, do not reschedule |
| `locked`      | another scut run held the same tasks.json                       | find the other run; reschedule after it       |
| `lost`        | started, then died without recording an outcome (reboot, OOM)   | check `log`; reschedule                       |

Rescheduling is safe. A run takes only `pending` tasks, so running the same
tasks.json again (now or with `--at`) resumes exactly the unfinished ones. It never
re-runs a `done` one.

## On Slurm

- On Slurm, `scut submit` moves finished tasks from `submitted` to `done`/`failed` using
  their `outcome.json`. A task whose wrapper was SIGKILLed has none and stays `submitted`.
- If `scut submit` stops with "sbatch accepted array ..., but ... could not be written",
  tell the user. When the job ids were kept in `unrecorded/`, the next `scut submit`
  records them; when they were not, do not run `scut submit` on that campaign again, and
  leave cancelling the array to the user.
- On Slurm, each job array is named `<experiment>-v<version>:<first>-<last>/<total>`: which
  campaign, and which 1-based range of its tasks. `squeue` and `sacct` show that name, and
  so does the subject of Slurm's mail for the array. A run that exited nonzero is `FAILED`
  in `sacct`.
- A run runs to its full `time_limit_minutes`; submitit's SIGUSR2 before it is kept from
  the run. At the limit it gets SIGTERM, then `KillWait` (120 s on DelftBlue) before
  SIGKILL; its `outcome.json` then says `signal` 15, and `sacct` says `TIMEOUT`. For
  measured work, suggest a time budget in the program itself, a few minutes below the limit (five is a safe margin).
- If Slurm requeues a task (preemption, `scontrol requeue`), the earlier attempt's `stdout`,
  `stderr`, `events/`, `outcome.json` and products are in `run_dir/attempts/<n>/`, and the
  `outcome.json` of the run itself has `restarts` (absent if never restarted). A time from a
  run with `restarts` is the last attempt's alone; say so when you report it. That is all scut
  does for a requeue: the earlier attempt already reported its end, so an "array finished" or
  "campaign finished" alert may have come while that task was still to run. Check `scut status`
  before you say a campaign is done. Not seen in practice, and untested under a real preemption.

## Cancelling

- To give up on a Slurm campaign (it fails more than it should, and the fix means
  `scut build` a new one), `scut abort --reason "..." --json`. **It kills running tasks and
  cannot be undone**: run `scut abort --dry-run --json` first, and only abort when the user
  asks. Never `scancel` a campaign by hand instead. It cancels that campaign's arrays only;
  `done`/`failed` tasks keep their results, everything else becomes `aborted`, `ABORTED.json`
  is written, and `scut submit` and `build --extend` refuse the campaign from then on.
  Tell the user a new campaign is the way on; do not edit `tasks.json` or delete
  `ABORTED.json`.

- `scut schedule cancel ID --json` removes a schedule that has not started.
- It **refuses a running one**. Never add `--stop` to a run you did not start in this
  conversation unless the user tells you to. That kills a live experiment.
- `scut schedule cancel --finished --json` tidies away finished schedules. Their
  logs and outcome files stay next to the tasks.json.
