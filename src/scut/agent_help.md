# Operating scut: instructions for an AI agent

You are driving `scut` on someone's behalf. Experiments are long and expensive, and
you will often not be the session that sees one finish. The rules below make your
actions verifiable and resumable.

## Always

- Pass `--json` to `build`, `submit --local`, `status`, `collect`, `schedule list`,
  `schedule cancel` and `alerts`. Stdout is
  then exactly one JSON object and logs go to stderr. On a refusal the object is
  `{"error": ..., "remedy": ...}` and the exit code is 1. Act on `remedy`; do not try
  to work around the refusal.
- Run `scut plan` before running anything. Read the resolved `argv` and check that it
  runs what the user asked for.
- After scheduling, **read `scheduled_for` back and tell the user**. `--at 22:00`
  means the *next* 22:00, which may be tomorrow.

## Where tasks run

A machine with Slurm (`sbatch` on PATH) runs tasks only through `scut submit`; one
without runs them only through `scut submit --local`; `scut --help` says which this
machine is. The other is refused, and the `remedy` says what to do. Do not look for a way around it: on a cluster, smoke-test by
building over a tiny glob and submitting that, never with a local run on the login node.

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
- Pick `--jobs` from the machine and the user's wishes, not the maximum. A scheduled
  run usually happens while nobody is watching.
- Never schedule the same tasks.json twice for overlapping times. The second run
  will just record `locked`.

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
| `locked`      | another scut run held the same tasks.json                       | find the other run; reschedule after it       |
| `lost`        | started, then died without recording an outcome (reboot, OOM)   | check `log`; reschedule                       |

Rescheduling is safe. A run takes only `pending` tasks, so running the same
tasks.json again (now or with `--at`) resumes exactly the unfinished ones. It never
re-runs a `done` one.

## Cancelling

- `scut schedule cancel ID --json` removes a schedule that has not started.
- It **refuses a running one**. Never add `--stop` to a run you did not start in this
  conversation unless the user tells you to. That kills a live experiment.
- `scut schedule cancel --finished --json` tidies away finished schedules. Their
  logs and outcome files stay next to the tasks.json.

## Refusals for the human, not for you

- **Lingering off.** User timers stop at logout, so scut refuses to schedule.
  Relay the remedy (`sudo loginctl enable-linger $USER`) to the user. Do not run
  sudo yourself. Pass `--no-linger-check` only if the user confirms the session will
  stay logged in.
- **The systemd user manager is not reachable.** You are probably not in a login
  session on that machine. Tell the user.

## Dependencies

- When you know of a program the campaign relies on that its `command` does not name (a
  solver that `minizinc` finds through its registry, a binary built from another repo, the
  experiment's own Python project), **declare it** in `[dependency.<name>]`: `git` for a
  source work tree, `file` for a compiled binary (with `git` on its repo), `command` for what
  is chosen at run time (`["minizinc", "--solvers-json"]`, paired with `file` on the
  executable it names). Only declared ones are checked.
- Do not ask the user for commit hashes: `build` pins each work tree to the commit checked
  out and logs it. Add `expect` only when the user names a version, as they named it (a tag
  or a hash).
- Check the `dependencies` lines of `scut plan` against what the user intends, and report
  them: they say which versions the results come from.
- A refusal at `build` means a work tree is dirty (changes, or untracked files that are not
  ignored) or not at `expect`. Never pass `--allow-dirty` unless the user explicitly accepts
  a campaign that no commit reproduces.
- A refusal at `submit`, `submit --local`, `--at` or `build --extend` means a dependency
  changed since the campaign was built; it lists every one. **Tell the user** which and
  both values; do not check out, rebuild or reinstall anything yourself to make the refusal
  go away, and do not edit `tasks.json`. The remedy is the user's choice: restore the
  recorded version, or `scut build` a new campaign.
- A scheduled run that refused when it fired is `failed`, with the reason in its outcome's
  `error`.

## Products, extending, collecting

- A program with `products = [...]` in its config is **`produced`** when it exited 0, was
  not signalled, and left every product non-empty in its run dir. It is a field next to
  `status`: `done` alone means only "exit 0". Report `produced` counts from
  `scut status --json` (`{counts, produced}`) when the user cares about outputs.
- `scut collect TASKS --product NAME --into DIR [--suffix .ext] --json` places the produced
  files under unique names. Run it as often as you like, including while the campaign
  runs. Report `not_produced`, the inputs that never made it, so the denominator stays
  honest. A refusal means a collected file would change; pass `--replace` only if the user
  agrees that whoever consumed the old file is fine.
- `scut build CONFIG -D... --extend TASKS --json` adds new inputs to an existing campaign
  and returns `{added, total}`. Use the **same** `-D` values as the original build, except
  those that only widen an input glob. A refusal names the first task that would change.
  Do not work around it with a fresh build unless the user wants a separate campaign.
  Never add `--allow-new-arms` without asking: it puts new factor levels on a different
  schedule from the old ones.
- `build` fills a `${KEY}` you did not pass with `-D` from values the user typed in earlier
  builds of that config, and logs `using stored KEY=...`. A build that was refused also
  keeps what the user typed, so a stored value can be the one that caused a refusal: check
  each against what the user intends. Pass `--no-input` so a missing
  one fails instead of waiting at a prompt (or at the full-screen form people get; it
  never appears with `--no-input` or without a terminal, and `-i` is for people only). Pass every `-D` explicitly when
  you extend, and do not rely on stored values: a stale one changes the tasks.
- On Slurm, `scut submit` moves finished tasks from `submitted` to `done`/`failed` using
  their `outcome.json`. A task whose wrapper was SIGKILLed has none and stays `submitted`.
- `scut status --json` also says what is happening now, next to the recorded `counts`
  (which keep their meaning): `effective` counts tasks as `pending`, `interrupted`,
  `queued`, `running`, `done`, `failed`, `killed` or `missing` (`submitted` if Slurm was not
  asked). **`missing`** is submitted, gone from the queue, with no outcome: Slurm killed it
  (`missing` counts the kinds: `timeout`, `oom`, `node_fail`, `cancelled`, `unknown`).
  Report missing tasks to the user; scut cannot requeue them yet. `arms` gives each arm's
  counts, and `arm_imbalance` is true when their completion differs by more than 10
  points. `backlog` (`not_submitted`, `quota`, `in_use`, `free`) says whether another
  `scut submit` would submit anything. On a Slurm machine this asks `squeue` and `sacct`
  once each; `--no-slurm` skips them. Do not poll it in a tight loop: once a few minutes
  is plenty, and never `--watch` (that is for people).
- On Slurm, each job array is named `<experiment>-v<version>:<first>-<last>/<total>`: which
  campaign, and which 1-based range of its tasks. `squeue` and `sacct` show that name, and
  so does the subject of Slurm's mail for the array. A run that exited nonzero is `FAILED`
  in `sacct`. Pass `--no-alerts` to `scut submit` only for a smoke test the user does not
  want mail about.
- An `array.finished` alert whose `failed_by_host` piles up on one node points at a broken
  node, not a flaky program: report the node to the user.

## Alerts

scut records what happened while nobody was watching as alerts, in a per-user store
(`~/.local/state/scut/alerts/`). Each has an `id`, a `kind`, a `severity` (`info`,
`warning`, `error`), a one-line `subject` (`<experiment>#<version>: <what happened>`), a
`detail` object, and, when it concerns one, its `campaign` (`tasks_path`, ...).

- **When you pick up a session, run `scut alerts --json`** (`{"alerts": [...]}`, the
  unacknowledged ones) and report them before doing anything else. Every command also
  prints them on stderr; read it.
- Acknowledge (`scut alerts ack ID --json`) only alerts you have reported to the user, or
  that they told you to clear. Never `--all` on your own: other campaigns' alerts are in
  the same store.
- Pushing alerts (desktop, mail, webhooks, a command) is set up in
  `~/.config/scut/alerts.toml`. It is the user's file: read it to know where alerts go, but
  do not create or edit it without asking. Webhook URLs in it are secrets; never print
  them. After the user changes it, `scut alerts test --json` checks every channel.

| kind                   | severity            | means                                                        |
| ---------------------- | ------------------- | ------------------------------------------------------------ |
| `campaign.finished`    | `info`, or `warning` if a task failed or was not produced | nothing is `pending` or `submitted` any more |
| `array.finished`       | `info`, or `warning` if a task failed | every task of one Slurm array has finished; `detail` counts failures per node (`failed_by_host`) |
| `campaign.halted`      | `error`             | a dependency changed under a running campaign                |
| `schedule.done`        | `info`              | a timed local run finished cleanly                           |
| `schedule.failed`      | `error`             | it ran and tasks failed, or it refused to start (see its `detail.error`) |
| `schedule.interrupted` | `warning`           | cut off by `--until` or a signal; its tasks are `pending` again |
| `schedule.halted`      | `error`             | stopped by a dependency change                               |
| `schedule.missed`      | `warning`           | it started too late and was skipped, or the timer never fired |
| `schedule.lost`        | `error`             | it started and never recorded an end (reboot, OOM)           |

## Where things are

- Outcome of a schedule: `<version_dir>/schedules/<id>.json`
- Its log: `<version_dir>/schedules/<id>.log`
- Per-task state and timestamps: `tasks.json`
- Per-run output: `run_dir/{stdout,stderr,events/}`
- Per-run outcome (exit code, signal, products, `produced`): `run_dir/outcome.json`
