# scut

A tool for researchers whose CV shouldn't read "expert in `sbatch` flags."

`scut` turns a TOML file describing an experiment — inputs, programs, factor levels — into a
Slurm job array, submits it within your quota, captures a structured event stream per run,
and tells you afterwards which node each task actually landed on. You describe the
experiment; it deals with the cluster.

```bash
uv tool install git+ssh://<host>/scut

scut build sweep.toml -Dhere=$PWD    # -> experiments/1/tasks.json, and latest -> 1
scut plan                            # 12 tasks; here is exactly what task 1 will run
scut submit                          # into the queue, within quota
scut status                          # how far along
scut nodes                           # which node ran what, recovered from sacct
scut doctor                          # what scut makes of this machine; run it first
```

scut runs on Linux: a cluster's login node, or your own Linux machine for local runs. On
Windows, use it over ssh on the cluster, and for local runs inside WSL2; why it does not run
on Windows itself is in [`docs/windows.rst`](docs/windows.rst).

**Documentation**: installing on a cluster, per-cluster facts (DelftBlue, Monash M3), Windows
and WSL2, a campaign end to end, timing on mixed CPU types, handing a campaign to someone else, and the
CLI reference are in [`docs/`](docs/index.rst). Build the site with
`uv run --group docs sphinx-build docs docs/_build/html`. This README is the config
reference.

## The config

One `[program]` block plus a `[factors]` table is a full factorial. Nothing here mentions
the wrapper, job arrays, or `sbatch`:

```toml
experiment_root = "${here}/experiments"

[input.instances]
arguments = ["solve", "path|${here}/inputs/**/*.json"]

[factors]
seed   = [1, 2]
solver = ["cbc", "scip"]

[program.run]
command     = ["python3", "${here}/prog.py", "--solver", "${solver}", "--seed", "${seed}"]
parser      = "${here}/parsers/mine.py"   # optional
redirect    = true                        # optional, default true
output_envs = false                       # optional, default false: dump env.txt per run
products    = ["result.json"]             # optional: files the run must leave in its run dir

[slurm]
experiment_name = "demo"
partition = "compute"
account = "my-account"    # optional: without it, Slurm charges your default account
constraint = "amd"        # optional: sbatch --constraint, e.g. one CPU type on a mixed partition
qos = "normal"            # optional: sbatch --qos, where the default QOS is not the one to use

[resource_limits]
time_limit_minutes = 40
cpus = 1
mem_per_cpu = 8000
```

- `${name}` is filled from `-Dname=value` at build time. Anything left unfilled is
  **asked for** when `build` runs in a terminal, one variable at a time, with tab-completion
  for paths (see below).
- Factor names (`${solver}`) and the per-task placeholders **`${input}`**, `${kind}`,
  `${name}` are resolved once per task instead.
- If `command` never mentions `${input}`, the input's kind and path are **appended** to it.
- **The rightmost factor varies fastest**, so put the factor whose levels you want compared
  last: its levels then land adjacent in the array, sharing a submission and a node pool.
- A level that is **several tokens, or none**, is a table factor: name each level, and give
  it the tokens it contributes. A token that is exactly `${lifting}` is replaced by them:

  ```toml
  [factors.lifting]
  base      = []                                    # flag absent
  lift      = ["-n", "5"]
  lift-cp26 = ["-n", "5", "--cp26-lifting-behavior"]

  [program.run]
  command = ["python3", "${here}/prog.py", "${lifting}", "--seed", "${seed}"]
  ```

  The level's *name* is what goes into the run dir (`seed=1+lifting=lift-cp26`) and each
  task's `factors`; `tasks.json` records what each name meant under `level_tokens`. Names
  are letters, digits, `_`, `.` and `-`, not starting with `-` or `.`. A table factor must
  be a token of its own (`"--x=${lifting}"` is refused), and its levels may use `-D`
  variables but not other factors or `${input}`. List and table factors combine alike, in
  file order. Reach for this before writing one `[program]` per cell: a flag fixed in
  eleven copies and missed in the twelfth is a confound `scut plan` will not show you.
- `command` is a token list. `scut` never runs anything through a shell.
- `products` are paths relative to the run dir (`$EXPERIMENT_RUN_DIR`). A task is
  **`produced`** when it exited 0, was not signalled, and left every product non-empty.
  That is a field next to `status`, not a status: a task can be `done` without being
  `produced` (it exited cleanly without its file, say a timeout reported as data), but never
  the reverse. `scut status` counts it.

### Variables you'd rather not retype

Each `${name}` is resolved **`-D` → remembered → prompt → error**:

- A value you *type at the prompt* is remembered in `.scut/variables.toml` beside the
  config, in a table per config file. A typed relative path that exists is stored as an
  absolute path. `.scut/` gitignores itself, so you don't need to edit your own `.gitignore`.
- `-D` always wins and is **never** remembered. It is an explicit one-off override.
- Every remembered value that is used is logged (`using stored data=...`). A remembered
  absolute path that no longer exists is a **warning**: this is how a moved dataset shows up
  before it reaches 6 000 tasks. `tasks.json` records each variable's source under
  `variable_sources` (`define` / `stored` / `prompt`).
- `--reprompt` asks for every remembered value again, offering it as the default: press
  Enter to keep it, or edit it in place. `--forget NAME` asks for one value from scratch.
  `--no-input` never prompts. No terminal at all (a batch job, CI) also means no prompt.
  The error then lists every missing name.
- What you typed is remembered when the build succeeds or is **refused** (a dirty or
  mismatched dependency, an extension that would change a task), but not when it fails with
  an error, so a typo that globbed 0 files is not kept. After a refusal, fix its cause and
  run `scut build --reprompt`: confirm the paths, correct the value that was wrong.

### Dependencies the command doesn't name

A campaign once ran against a solver build other than the one intended. Its command ran
`main.py`, `main.py` called `minizinc`, and `minizinc` found the solver through its own
registry, so nothing in the config said which build that was, and nothing could notice. You
**declare** such a dependency, and `scut` pins the campaign to what it finds at `build`:

```toml
[dependency.pumpkin]
git  = "${pumpkin_repo}"                                # the source: pinned to its commit
file = "${pumpkin_repo}/target/release/pumpkin-solver"  # the binary built from it

[dependency.minizinc-solvers]
command = ["minizinc", "--solvers-json"]                # which solver minizinc picks
```

There is no hash to copy anywhere. `scut build` logs what it pinned, and `scut plan` shows
it again:

```
dependency pumpkin: commit 5fabb54bf0b5 (v0.5.0-33-g5fabb54b), file sha256 0cfbbe3a3bf9
dependency minizinc-solvers: command output sha256 69b486c53b2b
```

From then on, `scut submit`, `scut submit --local`, a scheduled run (when you schedule it,
and again when it fires) and `scut build --extend` fingerprint every dependency again, and
**refuse** if any differs, listing all of them with both values. A scheduled run that refuses
records `failed`, with the reason. There is no override: restore what was recorded, or
`scut build` a new campaign. A rebuild is cheap and never overwrites, and one campaign
should mean one set of dependencies.

**And while it runs.** A Slurm campaign can wait in the queue for days after `submit`, and a
dependency rebuilt in that time would make its remaining tasks run something else: half the
campaign on one version, half on another, and nothing to say which half is which. So every
run hashes each `file` dependency, and the wrapper itself, again: before the program starts,
and after it exits, since a program may start the dependency minutes into its run. On Slurm,
the node also checks that the scut it imported is the one that submitted. The first run to
find a change **halts the campaign**: it writes `HALTED.json` next to `tasks.json`, saying
what changed, on which node, when, and both hashes, and exits with code 75. Every later run
finds that file and exits at once, starting nothing; on Slurm, the queued tasks drain within
seconds each. You hear of it through a `campaign.halted` alert and `scut status`.

Halted tasks go back to `pending`, since nothing ran, or what ran ran against something else.
A run that saw the change happen is not `produced`, and its task keeps
`dependency_changed: true` through the rerun, as evidence. Restore what changed, and the
next `scut submit` (or `--local`) checks it, moves `HALTED.json` to `halts/<time>.json`
and carries on; if it is still changed, `submit` refuses and says what the halt recorded.
If the change was intended, `scut build` a new campaign; the old one stays halted. Each
run's `outcome.json` records the hashes it ran with. `git` and `command` dependencies are
checked at `submit` only: a compute node may have neither git nor the tools.

Each kind answers one question:

- **`git`: is the source the same?** `build` records the full hash of the commit checked out,
  and the campaign is pinned to it. What is checked later is the **content** of the work
  tree, as its difference from that commit: changes to tracked files, and untracked files that
  are not ignored (build output usually is). Another commit checked out, an edit, or a new
  file are all differences. The path may be anywhere in the repository; the whole
  repository counts.
- **`file`: are these bytes the same?** The sha256 of one file. Use it for a compiled binary:
  a commit does not prove that the binary was rebuilt from it, so a compiled dependency
  wants `git` and `file` together.
- **`command`: does this probe print the same?** The sha256 of an argv's stdout. It
  identifies what the output identifies, and no more, so it is for what is *chosen* at run
  time rather than stored in one place: `minizinc --solvers-json` says which solvers are
  registered and where their executables are, not what is in them, so pair it with `file`.
  Output that varies by itself (a timestamp) makes every check fail. It runs where `build`
  and `submit` run, never on a compute node, in the current directory, so give it absolute
  paths.

**A script-based dependency** (say, a Python project run with `uv run`) is its work tree:
declare `git` alone. Its environment is pinned by its lock file, which is part of that work
tree, provided the command runs it with `uv run --frozen` (or `--locked`), so that the
environment is synced from the lock rather than the lock being updated.

```toml
[dependency.lifting]
git = "${project_dir}"    # main.py, its modules and uv.lock
```

**Pinning to a version you name.** Add `expect` (only with `git`) to make `build` refuse a
work tree that is not at that version: a tag (`expect = "v0.3.0"`), or any revision git
resolves, such as a hash prefix. Without it, the campaign is still pinned to whatever
`build` found; `expect` only moves the check to the moment you build.

**Dirty work trees are refused** at `build`, since no commit reproduces them. Commit or stash
the changes. Untracked files you don't want to commit (results, scratch) can be ignored in
that checkout alone by listing them in its `.git/info/exclude`; an ignored file is not
checked at all, so only do that for files the experiment does not read. If the campaign
really need not be reproducible, `scut build --allow-dirty` records it anyway, with a
warning, and `scut plan` marks the dependency `DIRTY`. Later checks then compare the changes
themselves, by hash, so the dirt cannot change either. This holds with `expect` too: the
commit must still be the one `expect` names, and the changes on top are allowed and recorded.

Only **declared** dependencies are checked. `scut` does not guess them from `PATH`, which would
be unreliable and hard to review. A `tasks.json` from before this feature has no
`dependencies` and is not checked.

## Writing a parser

A run's stdout and stderr are streamed live to a parser module of yours, which turns them
into `events/events-<ts>.jsonl` — the run's time series. Four optional hooks, all free to be
absent:

```python
def on_start(ctx):
    ctx.emit({"type": "meta", "parser": "mine"})


def on_stdout(ctx, line): ...
def on_stderr(ctx, line): ...
def on_exit(ctx, code):
    ctx.emit({"type": "meta", "exit": code})
```

`ctx.emit(dict)` appends one JSON object and **flushes**, stamping it with `_ts_us`: when it
was emitted, in integer microseconds since the Unix epoch. Integers, because a JSON reader may
parse a float into less precision than was written; microseconds, because the clock cannot be
trusted to the nanosecond, as reading it takes tens of nanoseconds itself. The stock parser's
`log_time_us`, when the program logged the line, is the same. `ctx.start_time_us` is when the
run's `Context` was made, and names the events file in whole seconds;
`ctx.run_dir` is the run's directory; `ctx.state` is yours to put anything in. Parsers are
experiment-specific by nature, so yours lives in your repo — `scut.parsers.loguru_evt`
ships as a working starting point to copy. The hooks and their arguments are described, with
types, by `scut.wrap.Parser`.

**A parser runs where the wrapper runs:** under the compute node's `python3`, which must be
**3.9 or newer**, with the standard library only. On a cluster whose system Python is older,
`module load` a newer one before `scut build`; the build records the interpreter it found.

Two things about how parsers are loaded, both of which exist because getting them wrong
cost real time:

- **A parser can import its siblings.** The parser's own directory goes on `sys.path`, and
  the module is named after its file, so two parsers can share a module instead of each
  carrying its own copy of the `| EVT ` contract — the copies drift.
- **Keep per-run state on `ctx.state`, never at module level.** `scut replay --root` loads
  the parser module *once* and reuses it for every run in the sweep; module-level state
  carries run 1's counters into run 2. A `Context` is built per run, so hanging state off
  it makes the isolation structural rather than a reset you have to remember.

The convention it implements, which is worth keeping: **your program logs a one-line JSON
payload behind a marker, and the parser lifts it out verbatim.**

```python
from scut.events import emit_event

emit_event({"type": "result", "objective": 42})  # -> "... | EVT {"type":"result",...}"
```

Nothing downstream then depends on the wording of your log messages. Matching on prose is
what made the previous generation of parsers go stale every time a line was reworded.
`emit_event` uses `loguru` when it is installed and falls back to stderr when it is not, so
adopting the convention does not mean adopting the dependency.

Re-parsing costs nothing and needs no re-run: `scut replay --parser new.py --root
experiments/latest` rebuilds every event file from the captured output.

## What ends up on disk

```
experiments/
  latest -> 3
  3/
    tasks.json                     the whole campaign: every command, factor, status, job id
    HALTED.json                    only while halted: which dependency changed, where, when
    halts/<time>.json              earlier halts, archived when the campaign resumed
    slurmlogs/
    nodes.tsv                      from `scut nodes`: each task's node, state, elapsed, features
    experiments/run/seed=1+solver=cbc/instances/setA/p1/
        stdout  stderr  argv.json  events/events-<ts>.jsonl  outcome.json
```

`outcome.json` is each run's sentinel. The wrapper deletes it (and the declared products)
when the run starts, and writes it last and atomically once the run has exited: exit code,
forwarded signal, each product's size and sha256, `produced`, and the dependency hashes the
run was checked against (or `halted`, or `dependency_changed`). A file left behind by a
killed run therefore never counts, so a program needs no write-to-temp-then-rename of its
own. On Slurm, `scut submit` reads these back and moves finished tasks out of `submitted`.
It also has four times, as integer microseconds since the Unix epoch: `started_at_us` (the
wrapper started), `program_started_at_us`, `program_exited_at_us` and `finished_at_us` (the
outcome was written).
The program's own time is the middle span; the outer two are the wrapper's, mostly hashing
the dependencies before and after the run, and Slurm's elapsed time counts them too.

`scut nodes` adds each node's features (CPU vendor and model, on sites that label nodes)
from one `sinfo` call, and warns when the campaign ran on more than one kind. It asks
`sinfo` only when it asked `sacct`: a saved sacct (`--sacct-file`) may be another
cluster's, so its features come from `--sinfo-file`, a saved `sinfo -N -h -o '%N|%f'`.

A numbered campaign dir can be copied to another machine and read there: `status`,
`collect` and `nodes --sacct-file` find the run dirs under wherever `tasks.json` now is
(for campaigns built since `tasks.json` records `campaign_dir`).

Run directories are named by their factors and their input path, so you can find a cell by
`ls` and a `grep`, without decoding a positional index.

## Chaining campaigns

When campaign A makes one file per task and campaign B runs over those files:

```bash
scut collect A/tasks.json --product model.fzn --into corpus/ --suffix .fzn
scut build certify.toml -Dcorpus=$PWD/corpus --extend B/tasks.json
scut submit B/tasks.json
```

Repeat the three as A makes progress. Each B task runs once, and the corpus stays one
campaign.

- **`scut collect`** places every `produced` task's product at
  `DIR/<run name><suffix>`. The run name is the task id, minus the program and the variant
  when the campaign has only one of each, so `a/PSP7.dzn` and `b/PSP7.dzn` stay
  `cases/a/PSP7.fzn` and `cases/b/PSP7.fzn` (invariant 2). It is safe while A runs, since
  `produced` is decided after exit. It is idempotent: a target with the same content is
  skipped, and one with different content (a rerun changed something someone may already
  have consumed) is a refusal unless you pass `--replace`. `--link hard|sym|copy` (default
  `hard`). `--json` reports `{collected, skipped, not_produced: [...]}`, where
  `not_produced` lists the inputs that never made it, with their exit codes.
- **`scut build --extend TASKS`** rebuilds the task list and appends only the tasks that are
  new (identity: program, factor values, input file), as `pending`. Existing tasks keep their
  id, status, run dir and history. The campaign keeps its number, and `tasks.json` gains an
  `extensions` log. It **refuses** if any existing task would change (its command, parser,
  products, run dir...), or if one disappeared. A `-D` change that only widens a glob
  passes; extending is for more inputs, not a different experiment. It also refuses **new
  arms of existing inputs** (a new factor level or program) unless you pass
  `--allow-new-arms`: they would run at another time on other nodes than the old arms, which
  is the confound invariant 1 exists to prevent.

## Why it is built this way

The design, and why scut rather than [mzn-bench](https://github.com/MiniZinc/mzn-bench),
[Row](https://row.readthedocs.io/) or [copperbench](https://github.com/tlyphed/copperbench),
is in the documentation's [Design](docs/design.rst) page. In short, it refuses to get four
things wrong, each of which once cost a real result and each pinned by a test in
`tests/test_invariants.py`:

1. **An instance's arms stay together**: same array, same submission, mostly the same node.
2. **Two runs can never share a directory.**
3. **A rerun never overwrites a previous one.**
4. **A killed run keeps its data.**

## Running locally, later

For a box that sits idle overnight. The run happens here, at a fixed time, as a systemd
user timer:

```bash
scut submit --local --at 22:00 --until 07:30 --jobs 8   # prints the resolved times
scut schedule list                                      # scheduled / running / done / ...
scut schedule cancel <id>                               # refuses a running one without --stop
```

`WHEN` is `+90m`-style, `HH:MM` (the *next* one, possibly tomorrow), or ISO-8601. When
scheduling, a relative `--until` counts from `--at`. `--dry-run` shows the unit files
and changes nothing.

- **A missed run is skipped, not run late.** If the machine was off or asleep and the
  run cannot start within `--grace` (15 min) of its time, it is recorded as `missed`.
  `--catch-up` makes it run however late.
- **`--until` and cancellation do not cost results.** At the deadline, running tasks get
  SIGTERM, which the wrapper forwards, and go back to `pending` marked `interrupted`.
  Tasks that were never started stay `pending`. Rerunning picks both up.
- **A stop reaches everything a task started.** Each local task runs in its own process
  group, and SIGTERM (then SIGKILL, 30 s later) goes to the whole group, so a program's
  own children (a solver, a shell script's commands) do not keep running after the
  deadline. A program that wants to wind its children down itself still gets the
  SIGTERM first-hand.
- **Lingering must be on** (`sudo loginctl enable-linger $USER`, once). Without it, user
  timers die at logout, so a run scheduled before walking away would never fire. scut
  refuses to schedule until then; `--no-linger-check` overrides that for a session that
  stays logged in.
- One run at a time per tasks.json: a second run finds it locked and does nothing (`locked`).
- Each run leaves `schedules/<id>.log` and `schedules/<id>.json` (its outcome) next to
  `tasks.json`.

Why systemd rather than cron:
- **The job is one-shot.** cron only does recurring jobs, and `at` is often not installed.
- **Each schedule is its own pair of files**, not a line in a shared crontab.
- **systemd can be asked what happened.** That is what lets `schedule list`, or an
  agent, tell `scheduled`, `running`, `done`, `failed` and `missed` apart.

**Agents** driving scut should run `scut agent-help`. It is the operating manual,
versioned with the binary, so it reaches an agent working in the *experiment's* repo,
which never sees this README. `scut agent-help --install-skill` adds a thin Claude Code
skill that points every project on the machine at it.

## Alerts

Some things happen while nobody is watching: a campaign finishes, a timed run fails, a
timer never fires because the machine was off. scut records each as an **alert**, in a
per-user store (`~/.local/state/scut/alerts/`, one file per alert), and every scut command
ends by showing the unacknowledged ones on stderr:

```
scut: 2 unacknowledged alert(s):
  warning lift#3: finished, 5980 of 6000 done, 20 failed
  error   lift#4: timed run lost, started and never recorded an end
  `scut alerts` lists them; `scut alerts ack ID` or `--all` clears them
```

```bash
scut alerts            # the unacknowledged ones (--all: every one; --json for scripts)
scut alerts ack 3f2a   # an id, or a unique prefix of one; or --all
scut alerts show 3f2a  # one alert in full, and what its kind means
scut alerts kinds      # every kind of alert, its severity, and what it means
```

- **Warnings and errors stay until you acknowledge them.** A campaign that finished with
  nothing failed is `info`: shown once, then acknowledged by itself.
- **What is recorded:** `campaign.finished` (by `scut submit` on Slurm once the last task has
  reported, by the local runner otherwise), `campaign.halted` (by the node or local run
  that halted it), and for a timed local run `schedule.done`, `failed`, `interrupted`,
  `halted` and `missed`. A run that died without recording an end
  (`schedule.lost`), or a timer that never fired, is noticed by the next scut command on
  that machine. `scut alerts kinds` lists the full catalogue.
- **Each event is one alert**, however many processes notice it: an alert's file is named
  after the event, and created only if it does not exist yet.
- The banner goes to stderr only, so `--json` output stays one object. Read-only commands
  (`plan`, `status`, ...) may write to the alert store, by recording or acknowledging an
  alert; they still never write `tasks.json`.

## Status

Extracted from a working four-script harness; private while the papers it supports are in
flight, public after.

## Development

**[uv](https://docs.astral.sh/uv/) is the only prerequisite.** It provides Python (3.11 or
newer), the virtualenv, the dev tools and the lock file; you never need `pip` or a system
Python for scut itself.

```bash
git clone <this repo> && cd scut     # a full clone: the version is derived from its tags
uv sync --locked                     # .venv with scut (editable) and the dev tools, as locked
uv run prek install                  # git hooks: format, lint, types on every commit
git config blame.ignoreRevsFile .git-blame-ignore-revs   # blame looks through the reformat
scripts/check                        # everything CI checks, ~30 s; run it before pushing
```

Optional, once per machine:

```bash
uv python install 3.9                # tests/test_wrap_floor.py runs the wrapper under the
                                     # oldest Python it supports; skipped without it
SCUT_SYSTEMD_TESTS=1 uv run pytest -m systemd   # 5 more tests against the real systemd user
                                                # manager (creates and removes timers), ~35 s
```

Day to day:

- **`uv run scut …`** runs your working copy. Its `scut.__version__` is fixed at the last
  `uv sync` and goes stale as you commit; the campaign's `scut_source` field (`git
  describe` of the checkout, shown by `scut plan`) is the exact one.
- **`scripts/check`** is the definition of done: `uv lock --check`, `ruff format --check`,
  `ruff check`, strict `mypy`, then `pytest` under `coverage` with a floor. CI runs the same
  script on Python 3.11 and 3.14, plus the wrapper under 3.9.
- **The tests behave the same everywhere**, a cluster login node included: they run as if
  the machine had no Slurm, and never submit anything.
- **The docs** are reStructuredText under `docs/` (no Markdown plugin), built by
  `scripts/check` with warnings as errors; the CLI reference is generated from the parser.
- **Editor type checking** with ty or pyright is fine; mypy is the one that decides.
- **Dependencies** go through `uv add` (runtime) or `uv add --dev` (tools), which keep
  `uv.lock` in step; never edit the lock file by hand. `wrap.py` takes none, ever.

[CONTRIBUTING.md](CONTRIBUTING.md) has the rules the checks enforce and how releases work;
[the toolchain spec](docs/specs/pedantic-toolchain.md) has why each tool was chosen.
AI agents working *on* scut start from [AGENTS.md](AGENTS.md) (agents *using* scut run
`scut agent-help` instead).

## License

MIT; see [LICENSE](LICENSE).
