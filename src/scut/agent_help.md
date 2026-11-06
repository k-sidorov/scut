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

On a cluster you have not used scut on before, run `scut doctor --json` once first: it
reports what scut infers about the machine (wrapper `python3`, submit quota and the QOS it
came from, `MaxArraySize`, partitions and node features, the user's accounts) and changes
nothing. Show the user any `warn` or `unknown` finding before submitting, in particular
a `running at once` warning: a default account (DelftBlue's `innovation` runs 1 task at a
time) makes a campaign crawl, and only the user can request a better one. Do not set
`[slurm] qos` to a QOS that requires a reservation.

On a cluster you are a guest on a shared machine whose staff watch how it is used:

- Start nothing that keeps running on the login node: no servers, no `watch`, no
  `sleep` loops. Check progress with one `scut status --json` when the user asks or a
  session starts, not on a timer, and do not poll `squeue`.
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
- Pick `--jobs` from the machine and the user's wishes, not the maximum. A scheduled
  run usually happens while nobody is watching.
- scut warns (on stderr) when `--jobs` is above the physical cores the run may use.
  If runtimes are part of the result, lower `--jobs` to that number; if they are not
  (instance generation, preprocessing), the warning can be ignored. Tell the user either way.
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
| `halted`      | a dependency changed while it ran; the campaign is halted       | see "Halted campaigns"; report, do not reschedule |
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

## Writing a config

A config (`sweep.toml`) describes one experiment: which inputs, which programs, which
factor levels. `scut build` turns it into one task per input × program × combination of
levels. Write it so that the arms of the user's comparison differ in exactly what is being
compared, and so that `scut plan` shows that.

```toml
experiment_root = "${here}/experiments"      # campaigns go to <root>/1, <root>/2, ...

[input.cases]                                # [input.<name>], one per input set
arguments = ["dzn", "path|${data}/**/*.dzn"] # a kind, then path|<glob>

[factors]
seed = [1, 2, 3]                             # a list factor: values

[factors.solver]                             # a table factor: named levels
cp-sat = ["--solver", "cp-sat"]
pumpkin = ["--solver", "pumpkin", "--lazy"]

[program.run]
command  = ["uv", "run", "--frozen", "--project", "${here}", "main.py",
            "--seed=${seed}", "${solver}", "--input", "${input}"]
products = ["result.json"]                   # optional

[dependency.main]                            # optional, but see below
git = "${here}"

[slurm]                                      # required even for local runs
experiment_name = "solver-cmp"
partition = "compute"
account = "my-account"                       # optional; omitted, Slurm charges the default
constraint = "amd"                           # optional: sbatch --constraint (node features)
qos = "normal"                               # optional: sbatch --qos

[resource_limits]                            # per task
time_limit_minutes = 40
cpus = 1
mem_per_cpu = 4000
```

### Variables

- `${name}` that is not a factor is a variable, filled at build from `-Dname=value`, else
  from a value the user typed in an earlier build of that config, else a prompt. Use
  variables for every path on this machine (`${here}`, `${data}`), not literal paths, so
  the user can rebuild elsewhere.
- Substitution is textual, before TOML is read. Inside a string, a value is text; outside
  one, it can supply TOML: `arm = [${arms}]` with `-Darms='"a", "b"'`.
- Only `${name}` is a placeholder: a bare `$` (`$1`, `$HOME`) is literal and needs no
  escape, and comments are never substituted. `$${` is a literal `${`. If `build` asks for
  a variable you did not mean to define, fix the config; do not supply a dummy `-D`.
- Pass `--no-input` so a missing value fails instead of waiting at a prompt. `build` logs
  `using stored KEY=...` for each remembered value; a remembered value can be one that
  caused an earlier refusal, so check each against what the user intends.

### Inputs

- Each `[input.<name>]` is `[kind, "path|<glob>"]`. `**` recurses. The kind is passed to the
  program as `${kind}`.
- A task's run name is its input's path **relative to the fixed part of the glob** (before
  the first wildcard), without extension, so `"${data}/*/*.dzn"` keeps the subdirectory in
  the name. Two files that differ only in extension (`p1.dzn`, `p1.json`) would share a
  name, and are refused at build: narrow the glob's extension.
- A glob that matches nothing is a warning, and an empty campaign is an error: read the
  task count `build` reports.

### Programs and factors

- `command` is a list of tokens. Nothing runs through a shell; for a pipe or a redirect,
  write a script and run that. Put `${input}` where the program takes its input. Without
  it, the kind and the path are **appended** to the command.
- Every program runs with every combination of factor levels. Use **several programs**
  for different executables. Use **factors** for variations of one: that keeps the
  variations in one place, where they cannot drift apart.
- A **list factor** (`seed = [1, 2]`) gives values, which are substituted inside a token
  (`"--seed=${seed}"`). Levels must be strings, numbers or booleans.
- A **table factor** (`[factors.<name>]`) names each level and gives the tokens it
  stands for, possibly none (`off = []`). Its `${name}` must be a token of its own, and is
  replaced by those tokens. Use it when arms differ in more than one token, or in a flag
  being present, rather than writing one program per cell: a flag missed in one copy of
  twelve is a confound `plan` will not show. Level names become run dir names: letters,
  digits, `_`, `.`, `-`, not starting with `-` or `.`. A level's tokens may use variables,
  not other factors or `${input}`.
- Factors combine in file order, **the last one varying fastest**: put the factor being
  compared last, so that its levels are adjacent in the array, share a submission, and run
  on the same nodes.
- If timings matter and `scut doctor` shows a partition whose nodes have different CPU
  features (e.g. Intel and AMD), set `[slurm] constraint` to one of them, and tell the
  user: a mixed partition can put two inputs on different CPU types even when each
  input's arms share a node pool. After a run, `scut nodes` writes each task's node
  features to `nodes.tsv` and warns if more than one kind was used.

### Products and dependencies

- When the user cares about an output file, list it in `products` (paths relative to the
  run dir). A task is then `produced` only if it exited 0, was not signalled, and left every
  product non-empty, which `status` and `collect` report.
- When you know of a program the campaign relies on that its `command` does not name (a
  solver that `minizinc` finds through its registry, a binary built from another repo, the
  experiment's own Python project), **declare it** in `[dependency.<name>]`: `git` for a
  source work tree, `file` for a compiled binary (with `git` on its repo), `command` for what
  is chosen at run time (`["minizinc", "--solvers-json"]`, paired with `file` on the
  executable it names). Only declared ones are checked. A Python project run with
  `uv run --frozen` is its work tree: `git` alone.
- Do not ask the user for commit hashes: `build` pins each work tree to the commit checked
  out and logs it. Add `expect` only when the user names a version, as they named it (a tag
  or a hash).

### Checking it

- Build it (over a narrow glob first, if inputs are many), then `scut plan TASKS`. Check
  the task count against inputs × programs × levels, and read the resolved `argv`.
- Read `scut plan TASKS --index N` for one task of **each level** of each table factor,
  and check that the tokens are the ones the user meant.
- Check the `dependencies` lines of `plan` against what the user intends, and report them:
  they say which versions the results come from.

## Dependency refusals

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

## Halted campaigns

Every run checks the declared `file` dependencies and scut's own wrapper again, before and
after it runs; on Slurm the node also checks that scut itself is the one that submitted.
The first run to find a change writes `HALTED.json` next to the `tasks.json`, and every
run after it exits at once with code **75**, starting nothing. Halted tasks go back to
`pending` (nothing ran, or what ran ran against something else); one that saw the change
during its run is also flagged `dependency_changed: true` in `tasks.json`.

- You see it as a `campaign.halted` alert, `"halted": {...}` in `scut status --json`
  (`null` when not halted), a local run that exits 75 with outcome `halted`, and Slurm
  tasks that `FAILED`. A halted Slurm campaign's queued tasks drain within seconds each;
  that is intended, do not `scancel` them.
- **Tell the user** what the halt recorded: which dependency, its path, both hashes, the
  node and the time. Do not restore, rebuild or reinstall anything yourself, and never
  delete or move `HALTED.json`.
- To resume, the user restores what changed; then `scut submit` (or `--local`) checks it,
  moves `HALTED.json` to `halts/<time>.json` and goes on with the `pending` tasks. If it
  is still changed, `submit` refuses and says what. If the change was intended, the
  answer is a new campaign, `scut build`; the old one stays halted.

## Products, extending, collecting

- `produced` is a field next to `status`: `done` alone means only "exit 0". Report
  `produced` counts from `scut status --json` (`{counts, produced}`) when the user cares
  about outputs.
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
- Pass every `-D` explicitly when you extend, and do not rely on stored values: a stale
  one changes the tasks.
- On Slurm, `scut submit` moves finished tasks from `submitted` to `done`/`failed` using
  their `outcome.json`. A task whose wrapper was SIGKILLed has none and stays `submitted`.
- On Slurm, each job array is named `<experiment>-v<version>:<first>-<last>/<total>`: which
  campaign, and which 1-based range of its tasks. `squeue` and `sacct` show that name, and
  so does the subject of Slurm's mail for the array. A run that exited nonzero is `FAILED`
  in `sacct`.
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
  `~/.config/scut/alerts.toml`. **Everything under `~/.config/scut` is the user's, and
  holds secrets** (webhook URLs, in the file or in the `url_file`s it names). Do not read,
  print, create or edit anything there, even when asked to debug alerts: ask the user what
  it sets up, and suggest changes for them to make. After they change it,
  `scut alerts test --json` checks every channel (`channels`) and says what else to fix
  (`advice`); it pushes a test alert, so run it only when they ask.
- If `scut agent-help` ends with **"Tell the user, before anything else"** (`tell_the_user`
  with `--json`), relay it to the user first. It recommends settings that stop you reading
  `~/.config/scut`; never add them yourself. A harness other than Claude Code gets no such
  note: if yours can deny you a directory, recommend that the user deny `~/.config/scut`.
- `scut alerts show ID --json` gives one alert in full, with `means`, what its kind means.
  `scut alerts kinds --json` gives the table below.
- **Mute a campaign nobody needs to hear about**: a smoke test, or a throwaway run you
  start on your own (overnight, say). `scut alerts mute [TASKS_PATH] --json` before you
  submit it; its alerts are then recorded (`"muted": true`, still in `scut alerts`) but
  pushed on no channel, not shown in the banner, and Slurm sends no job mail for its
  arrays. It works the same locally and on Slurm, and `scut status --json` says
  `"muted"`. Never mute a campaign the user started, or unmute one, without asking;
  `scut alerts unmute` affects only alerts emitted after it.

| kind                   | severity  | means |
| ---------------------- | --------- | ----- |
| `campaign.finished`    | `info`, or `warning` if a task failed or was not produced | nothing is `pending` or `submitted` any more |
| `array.finished`       | `info`, or `warning` if a task failed | every task of one Slurm array has finished; `detail` counts failures per node (`failed_by_host`) |
| `campaign.halted`      | `error`   | a dependency changed under a running campaign |
| `schedule.done`        | `info`    | a timed local run finished cleanly |
| `schedule.failed`      | `error`   | a timed local run ran and tasks failed, or it refused to start (see its `detail.error`) |
| `schedule.interrupted` | `warning` | a timed local run was cut off by `--until` or a signal; its tasks are `pending` again |
| `schedule.halted`      | `error`   | a timed local run was stopped by a dependency change |
| `schedule.missed`      | `warning` | a timed local run started too late and was skipped, or its timer never fired |
| `schedule.lost`        | `error`   | a timed local run started and never recorded an end (reboot, OOM) |

## Where things are

- Outcome of a schedule: `<version_dir>/schedules/<id>.json`
- Its log: `<version_dir>/schedules/<id>.log`
- Per-task state and timestamps: `tasks.json`
- Per-run output: `run_dir/{stdout,stderr,events/}`. Each event carries `_ts_us`, when it
  was emitted, and the stock parser's also `log_time_us`, when the program logged it: both
  integer microseconds since the Unix epoch
- Per-run outcome (exit code, signal, products, `produced`, the dependency hashes it ran
  with, and `halted` or `dependency_changed`): `run_dir/outcome.json`. Its times, as integer
  microseconds since the Unix epoch: `started_at_us` (wrapper), `program_started_at_us`,
  `program_exited_at_us`, `finished_at_us`;
  time a program by the middle two, not by Slurm's elapsed time, which includes the
  wrapper's dependency checks
- Why a campaign is halted: `<version_dir>/HALTED.json`; earlier, resumed halts:
  `<version_dir>/halts/`
