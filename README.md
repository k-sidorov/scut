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
scut status                          # how far along (--watch to keep looking)
scut view                            # the same, full-screen: per arm, per task, live
scut nodes                           # which node ran what, recovered from sacct
```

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
account = "my-account"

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
- Only the braced `${name}` is a placeholder. A bare `$` is literal, so `"{print $1}"` for
  awk or `"echo $HOME"` for `sh -c` reach the program unchanged, and comments are never
  read, so a header may mention `$EXPERIMENT_RUN_DIR` or `${name}` freely. For a literal
  `${`, write `$${`.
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
- With the `tui` extra installed, the prompt is a **form** instead: every variable on one
  screen, in file order, under your shell prompt. `-D` values are shown locked, remembered
  ones filled in (a path that has gone is flagged), missing ones empty. Tab completes paths;
  under each variable is the first line that uses it; ^T (or a click) shows every one,
  ^O does so for all variables at once.
  A form taller than the terminal scrolls its variables, keeping the counts below in view.
  Below the variables, as you type: each `[input.*]` glob with the files it matches (or
  the variable it waits for), the arms, and the tasks they make. The task count appears
  as soon as the globs are filled, marked "if it builds" until every value is in, since
  a value such as a solver's path decides whether the build works, not its size.
  Each `[dependency.*]` is checked as soon as its values are in, by the rules the build
  applies: a work tree's branch and commit, whether it is at its `expect`, and whether it
  is dirty (a refusal to come, or a warning with `--allow-dirty`); whether a `file` is
  there and executable, and a `command` on `PATH`. So is each program's first token,
  which every task starts. Nothing is hashed or run until you build.
  Esc aborts and remembers nothing. After the build it prints the equivalent
  `scut build ... -D...` command, which builds the same without asking. `-i` shows the form
  even when nothing is missing, to review the remembered values; `SCUT_NO_TUI=1` keeps the
  line prompts.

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
    running.json                   while a local run goes: which tasks are in flight
    HALTED.json                    only while halted: which dependency changed, where, when
    halts/<time>.json              earlier halts, archived when the campaign resumed
    MUTED.json                     only while muted: push no alerts about it (`scut alerts mute`)
    finished/                      on Slurm: tickets that tell which task finished last
    slurmlogs/
    experiments/run/seed=1+solver=cbc/instances/setA/p1/
        stdout  stderr  argv.json  events/events-<ts>.jsonl  outcome.json
```

`outcome.json` is each run's sentinel. The wrapper deletes it (and the declared products)
when the run starts, and writes it last and atomically once the run has exited: exit code,
forwarded signal, the host, each product's size and sha256, `produced`, and the dependency
hashes the run was checked against (or `halted`, or `dependency_changed`). A file left behind by a
killed run therefore never counts, so a program needs no write-to-temp-then-rename of its
own. On Slurm, `scut submit` reads these back and moves finished tasks out of `submitted`.
It also has four times, as integer microseconds since the Unix epoch: `started_at_us` (the
wrapper started), `program_started_at_us`, `program_exited_at_us` and `finished_at_us` (the
outcome was written).
The program's own time is the middle span; the outer two are the wrapper's, mostly hashing
the dependencies before and after the run, and Slurm's elapsed time counts them too.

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

## Why it exists, and why not something else

It grew out of a pile of scripts written after
[`ConSol-Lab/gourd`](https://github.com/ConSol-Lab/gourd) — which did this job well —
stopped being maintained (its last commit is from June 2025). `scut` is the same shape,
quite a bit smaller, and this time the parts that matter have tests.

Two maintained tools come close enough that the question comes up, and each is the better
choice somewhere:

| Tool | Better than `scut` at | Why not here |
| --- | --- | --- |
| [Row](https://row.readthedocs.io/) | the workflow model: products, idempotent completion, extending sweeps | no job arrays, so few submissions *or* high concurrency, never both |
| [copperbench](https://github.com/tlyphed/copperbench) | measurement: runtimes that do not depend on what else the node is doing | that needs the cluster set up for it; without it, its run order confounds arm with time |
| gourd | — | unmaintained |

### Why not Row?

[Row](https://row.readthedocs.io/) (glotzerlab) is the obvious question to ask here. It is
a mature, actively maintained Rust CLI for exactly this problem — a workspace of
directories each carrying a JSON value, *actions* applying commands to *groups* of them,
a directory *completed* when the action's declared products exist. It is a better workflow
model than this one in almost every respect except the single one our throughput depends
on, and it was evaluated properly before `scut` was written.

**Row has no job arrays; it submits one `sbatch` job per group.** That welds two
quantities together that we need apart. The workload here is thousands of one-CPU,
five-minute tasks — the shape that backfills best on a contended cluster — and the way to
run it is ten arrays of a thousand: ten submission records, ten thousand independently
schedulable units. Row reaches either few submissions *or* high concurrency, never both:

| Configuration | `sbatch` jobs | Concurrency | Wall-clock |
| --- | --- | --- | --- |
| **Arrays (what `scut` does)** — 10 × 1 000 | 10 | backfill-limited | 10 000 × 5 min ÷ concurrency |
| Row, `maximum_size = 1` | 10 000 | same | same, plus 15–80 min of `sbatch` round-trips |
| Row, `maximum_size = 200` | 50 | 50 | ~16.7 h (200 serial × 5 min) |
| Row, size 48 + parallel driver | 208 | 48 per job | fast per job; 48-CPU allocations queue badly |

This is a property of Row's design, not a missing flag: a group *is* a job throughout, in
the completion epilogue and the per-directory job-id cache as much as in the scheduler.
`row submit -n <N>` handles quota *management* cleanly — better than `scut submit` does,
since eligibility is derived from products rather than a mutable status field — but it
does nothing for quota *efficiency*, and the deeper loss is backfill.

A hybrid was considered and declined too. `row show directories --action run --eligible`
is a perfectly good seam: Row owns the workspace, values, products and state; `scut` owns
arrays and quota. The objection is not mechanism but **two models of what a task is**, with
us owning the impedance mismatch — and this project's two worst data losses (run
directories named by stem silently overwriting each other; a confounded submission order
voiding an entire ablation) were both joins between two representations that disagreed.

**What Row is better at, and we should steal:**

- *Completion is idempotent.* A directory is done when its products exist; everything else
  is eligible again next submit, so transient failures self-heal. `scut` sets a task to
  `submitted`, and only a finished run's `outcome.json` (the sentinel, now stolen) moves it
  on. **A run whose wrapper was itself SIGKILLed, or lost to a node failure, still stays
  `submitted` forever and is never retried.**
- *Sweeps extend incrementally.* Add inputs, and only the new points run. Stolen in part:
  `scut build --extend` appends new inputs to a campaign, but refuses new arms of existing
  inputs by default (invariant 1).
- *The parameter point is the record, not the path.* `scut` is halfway there: `tasks.json`
  carries each task's `factors` explicitly. A per-run statepoint beside `argv.json` would
  finish the job and make provenance independent of directory naming.
- *Blocking is declarative.* `sort_by` + `split_by_sort_key` puts an instance's arms in one
  job on one node by construction. `scut` approximates it by ordering (~81 % co-located)
  and measures the rest with `scut nodes` — adequate, and it costs nothing new.

**What would reopen this:** runs long enough that per-job overhead is negligible with only
tens of concurrent jobs; an array-emitting backend in Row (a fork or a substantial upstream
PR, not a config change); or a cluster quota model where array elements stop being the
efficient unit.

### Why not copperbench?

[copperbench](https://github.com/tlyphed/copperbench) comes from Fichte, Geibinger, Hecher
and Schlögel, *Parallel Empirical Evaluations: Resilience despite Concurrency* (AAAI 2024).
It is the closest tool in purpose: it turns a list of configurations and a list of
instances into one Slurm job array, and wraps every run so that its runtime can be
trusted. Its answer to noisy neighbours is the right one wherever it is available:
**remove the noise.**

- The shared L3 cache is partitioned with Intel RDT (`resctrl`) from a Slurm prolog.
  Core requests are rounded up to whole memory lines. Each run gets the same slice of the
  memory hierarchy however busy the node is.
- The CPU frequency is fixed with `--cpu-freq`. Each run goes through a patched
  `runsolver` (time and memory limits on the whole process tree) and `perf stat`, with its
  inputs copied to `/dev/shm` first. Each run also records its node, CPU, kernel and cache
  mask.

The paper measures what this buys. Without partitioning, CDCL solvers ran up to ~20 %
slower at 24 per node, and their run-to-run spread grew 5–7×. With it, runtimes stopped
depending on the neighbours, at a fixed cost of 5–7 % and 8 runs per node on their
hardware. A runtime becomes a property of the solver, the instance and the partition, not
of what else the node was doing.

**That has to be set up by whoever runs the cluster.** Several pieces belong to the
cluster, not the user:

- the prolog;
- the `resctrl` groups;
- `/opt/runsolver` (patched) and `/opt/clearcache`;
- a Slurm that honours `--cpu-freq`.

The defaults (partition, cores and memory lines per node) are the authors' own cluster's.
A user of someone else's cluster gets none of this, and then a second property starts to
matter: copperbench emits its runs **configuration-major**, into a single array (`for
config: for instance: for run` in `bench.py`). Slurm tends to start array elements in index
order. With the `max_parallel_jobs` throttle in particular, each configuration then runs in
its own stretch of time, and whatever the cluster did during that stretch is credited to
that configuration. That is the confound invariant 1 below exists to prevent. On
copperbench's own setup it is harmless, because isolation makes the order irrelevant.
Without isolation, the order is all the protection there is.

So the two tools answer different questions:

- **copperbench removes the noise**, if you can get the cluster set up for it, at a fixed
  cost in speed.
- **`scut` makes the noise non-differential.** It cannot stop neighbours from slowing a run
  down. By keeping an instance's arms together (same array, same submission, mostly the
  same node), it makes the slowdown land on every arm alike, and `scut nodes` measures how
  well that worked. It needs nothing from the admins and costs no throughput.

They do not exclude each other. On an isolated cluster, `scut`'s ordering still guards what
isolation cannot: differences between nodes, and drift over the days a campaign spends in
the queue.

**What copperbench does better, and we could steal without admin rights:**

- recording per run what the node actually was;
- limits enforced on the whole process tree, not just the Slurm walltime;
- inputs staged to node-local memory before the clock starts.

Staging *outputs* there too, as it does, would cost invariant 4: a run killed before its
cleanup loses everything it wrote.

**What would make it the better choice:** being more than a user of your cluster, such as a
group-owned cluster, or admins willing to install the prolog and the resource layout.

## The four things it refuses to get wrong

Every one of these is a bug that already happened to somebody and cost a real result. They
are the reason to use this rather than a `for` loop and an `sbatch` template, and each is
pinned by a test in `tests/test_invariants.py`:

1. **An instance's arms stay together.** Tasks are emitted instance-major, and array chunks
   are rounded to whole per-input blocks, so the arms you intend to compare share a job
   array, a submission and a node pool. Emitting program-major instead puts each arm in its
   own array at its own time on its own nodes — which confounds arm with hardware exactly.
   That silently cost one ablation its result: identical iteration counts, but one arm ran
   2.5–3× slower per iteration because it drew the later array.
2. **Two runs can never share a directory.** Run names are the input path *relative to the
   fixed prefix of its glob*, so `testset_a/PSP7.dzn` and `testset_b/PSP7.dzn` stay
   distinct. Naming by stem collapsed them, and the second silently overwrote the first's
   output. A name collision is now a hard refusal at build time, naming both files.
3. **A rerun never overwrites a previous one.** Each `build` allocates the next integer
   directory and repoints `latest`. The filesystem listing is the state; there is no counter
   to drift.
4. **A killed run keeps its data.** The event file is line-buffered and flushed per event,
   and the wrapper forwards `SIGTERM`/`SIGXCPU` to your program rather than dying and
   leaving it orphaned — because the runs you most want to inspect are the ones that hit the
   wall clock. Relatedly, **the wrapper never outlives its program**: its read loop used to
   be able to reach a `select()` with both pipes already closed, which blocks in
   `epoll_wait` for ever. A task that hit it spent its entire allocation doing nothing,
   emitted no exit event, and ignored `SIGTERM` — measured at two runs in three for a
   fast command.

## Notes for the curious

- **The wrapper is internal.** `scut` starts each task through a small stdlib-only wrapper
  that tees, parses and records. You never name it in a config. It runs under a **system**
  `python3` — deliberately not scut's venv and not your project's — so a batch job never has
  to have scut's environment active to run its own program. The interpreter and wrapper path
  actually used are recorded in `tasks.json`.
- **A failed run is `FAILED` in Slurm.** When a run exits nonzero, the task's Python
  function raises, so `sacct` (and `scut nodes`) shows it as `FAILED`, not `COMPLETED`,
  and Slurm's failure mail fires. Its exit code and output are in its run dir as before.
- **`scut submit` is re-runnable.** It reads your `MaxSubmitPU` and drains as much of the
  backlog as fits, persisting after every batch. Run it again tomorrow for the rest.
- **`scut submit --local`** runs the tasks right here, no scheduler: with `--jobs` and
  `--at`, for real results from an idle machine of your own (below). A `--jobs` above the
  physical cores it may use gets a warning: hyperthreads of one core slow each other down,
  which blurs every timing.
- **One way of running per machine.** Where Slurm is (`sbatch` on PATH), local runs
  (`submit --local`, `scut run`) are refused: a shared login node is no place for them.
  Where it is not, `submit` and `nodes` are refused, naming `--local` and `--sacct-file`.
  To smoke-test a config, build it over a tiny glob and `scut submit` that. `scut --help`
  says which kind of machine scut takes this one for, and marks what it refuses here.
- **Slurm-only, on purpose.** The `sacctmgr` / `sacct` / `submitit` specifics are not hidden
  behind an abstraction — a scheduler abstraction over one scheduler is a liability.
- **Legacy configs still parse.** The old `binary` + `arguments` form (where you spelled the
  wrapper invocation yourself) is read, warned about, and passed through unwrapped.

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

### Being told without asking

To be pushed alerts, write `~/.config/scut/alerts.toml`. It is yours, not the
experiment's: it holds addresses and webhook URLs, which do not belong in a `sweep.toml`
you share with coauthors, and each machine (your laptop, the cluster) has its own.

```toml
[desktop]                          # a desktop notification (notify-send)

[mail]                             # through the `mail` command; on DelftBlue, /bin/mail
to = "you@tudelft.nl"
format = "text"                    # or "html" (sent through sendmail)
emoji = false                      # true starts the subject with ✅, ⚠️ or ❌

[[webhook]]                        # ntfy: install the app, subscribe to a topic nobody
url = "https://ntfy.sh/scut-7f3a9c2e41"   # can guess; the topic name is the password
format = "ntfy"

[[webhook]]                        # a Slack or Mattermost incoming webhook, its URL
url_file = "secrets/slack"         # in a file of its own, next to this one (see below)
format = "text"                    # "json" posts the alert record as it is

[[command]]                        # anything else (Matrix, Telegram, a sound...): the
argv = ["/home/you/bin/scut-alert"]  # alert as JSON on stdin; never run through a shell
min_severity = "error"
```

- **Success is opt-in.** Every channel above takes `min_severity`, `warning` by default;
  set `"info"` to also hear about campaigns that finished cleanly. `[slurm]` (see
  [On Slurm](#on-slurm)) is the exception: its `mail = "failures"` or `"all"` plays that
  part, since Slurm, not scut, decides when it mails.
- `scut alerts test` pushes a test alert to every channel and says which ones work. Run
  it once after editing the file, not when you are waiting for a real alert.
- **The process that notices an event pushes it at once.** A push that fails is retried by
  your later scut commands, at most every 5 minutes, for a day; the alert's record then
  says it gave up. Pushes never fail the run or command that made them, and logs never
  print a webhook URL in full.
- Without the file, nothing is pushed and the banner is all there is.
- On a cluster, compute nodes usually have no network, so webhooks only go out from the
  login node, when a scut command runs there. `[mail]` works from the nodes too.
  `[desktop]` only works on a cluster if you forward notifications over ssh; `scut alerts
  test` mentions it, and otherwise scut leaves it to you.

#### Keeping the secrets secret

A webhook URL is a password: whoever has it can post to your channel (or, for ntfy, read
it). Two kinds of reader can get at it, and each needs its own defence:

- **Other people on the same machine: file permissions.** Keep the URL in a file of its
  own with `url_file` (relative to `alerts.toml`, or `~/...`) and `chmod 600` that file.
  Home directories on a shared cluster are often readable by your whole group;
  `scut alerts test` warns about any file holding a URL that others can read. With the
  URL in its own file, the rest of `alerts.toml` can also be shown to someone, or kept in a
  dotfiles repository, without the secret. Environment variables are not offered, on
  purpose: Slurm copies your shell's environment into every job, a timed run's systemd
  service never sees it, and every program scut starts would inherit it (see
  [systemd's notes on credentials](https://systemd.io/CREDENTIALS/) and
  [OWASP's Secrets Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)).
- **An AI agent working for you: the agent's own rules.** File permissions do nothing
  here: the agent runs as you, so whatever you can read, it can read, `url_file` and
  `chmod 600` included. `scut agent-help` tells agents not to touch `~/.config/scut`,
  which works most of the time. For Claude Code, a rule in `~/.claude/settings.json`
  enforces it:

  ```json
  { "permissions": { "deny": ["Read(~/.config/scut/**)", "Edit(~/.config/scut/**)"] } }
  ```

  It stops the agent's file tools and the shell commands Claude Code recognises (`cat`,
  `sed`, `tee`, redirections), but not scut, which still reads its config when it pushes.
  Without it, the first `scut agent-help` an agent runs asks the agent to recommend it to
  you. It is not watertight: a script the agent writes (`python3 -c 'open(...)'`) is not
  stopped. Claude Code's sandbox (`sandbox.filesystem.denyRead`) would stop that too, but
  also scut when the agent runs it, so alerts from those runs would not be pushed. See
  [Claude Code's permissions](https://code.claude.com/docs/en/permissions) and
  [sandboxing](https://code.claude.com/docs/en/sandboxing).

### Muting a campaign

A smoke test, or a throwaway campaign an agent runs overnight, should not wake you up:

```bash
scut alerts mute            # the latest campaign; or give its tasks.json
scut alerts unmute
```

A muted campaign's alerts are still recorded, and `scut alerts` lists them, marked
`(muted)`, but they are pushed on no channel, the banner does not show them, and arrays
submitted while it is muted get no Slurm job mail. That holds for everything that alerts
about it: local and timed runs, the compute nodes, a later `scut submit`. The mute is a
file in the campaign's directory, `MUTED.json`, so `ls` shows it and it goes when the
campaign does; `scut status` and `scut submit` say when a campaign is muted. Unmuting
affects what happens next: alerts recorded while muted are not pushed afterwards, and
arrays already queued keep the mail setting they were submitted with.

### On Slurm

Compute nodes usually have no network, but they can send mail: on DelftBlue, `/bin/mail`
works from a node and arrives from your own address. So with `[mail]` in
`~/.config/scut/alerts.toml` (on the cluster), the nodes tell you themselves:

- **`array.finished`**: the last task of each array mails how many of its tasks failed,
  **per node**, and which run directories to look in. Failures piling up on one node are a
  broken node, which no single failed run shows.
- **`campaign.finished`**: the last task of the whole campaign mails the final counts.

These go out within seconds of the event, with scut's own subject and body. Which task
is last is settled with numbered ticket files under `<campaign>/finished/` (see
`tally.py`), since several nodes finish at once and their view of a directory can lag.
`finished/` is only alerting's scratch space: the record of each run stays its
`outcome.json`, and `tasks.json` is still only written by `scut submit`. With
`min_severity = "warning"` (the default), only arrays with failures mail.

What the nodes cannot report is a task that never got to its end: a failed node, or a job
killed at its time limit. Its array then never counts as finished. That is what Slurm's
own job mail is for. Each job array is named after its campaign and the tasks it holds,
`lift-v3:1-1000/6000` (experiment `lift`, campaign 3, tasks 1 to 1000 of 6000), which is
what `squeue` and `sacct` show, and Slurm's mail for an array carries that name:

```toml
[slurm]                  # in ~/.config/scut/alerts.toml
mail = "failures"        # an array mails if any of its tasks failed; "all": also when none did
```

- One mail per array (at most 1000 tasks), not per task. `[mail]` plus
  `mail = "failures"` is the pairing to use: scut's mails for what finished, Slurm's for
  what was killed.
- Without `[slurm]`, Slurm sends no mail.
- Slurm writes these mails itself, so `[slurm]` takes no `min_severity`, and `[mail]`'s
  `format` and `emoji` do not apply to them.
- There is no `mail_user`: DelftBlue refuses `--mail-user` and always mails your TU Delft
  address.

## Watching a campaign

`scut status` counts what `tasks.json` records, and below it what is happening *now*: a task
that is `submitted` there is `queued` (with Slurm's reason), `running` (with its node), or
`missing`, killed by Slurm before its wrapper could write an outcome. `sacct` says why:
`timeout`, `oom`, `node_fail`, `cancelled`, or `unknown` once accounting has forgotten it.
Under the counts, each arm's progress: arms that drift apart (more than 10 points of
completion) are the confound the task order exists to prevent, so they are flagged. And the
backlog: how many tasks are not submitted yet, and how much of the quota is free for the
next `scut submit`.

`scut status --watch` redraws that every minute (`--interval`, at least 30 s). `scut view`
is the same, full-screen, with every task in a table:

```bash
uv tool install 'scut-cli[tui] @ git+ssh://<host>/scut'   # the viewer needs Textual
scut view                    # experiments/latest/tasks.json
```

- Before anything has run it shows the plan: every task, and the full command line of the
  one under the cursor. `/` filters (`arm=run/seed=1`, `set=hard`, `state=failed`, or
  words of the task id), so checking one task per arm takes a few keys.
- Once it runs: state, node, run time and Slurm's reason per task; `f` cycles through
  failed, missing, running, queued, ... Enter shows one task in full: where it ran, its
  factor levels, its command, its `outcome.json`, the end of its stdout and stderr, and
  its last events. There, `c` copies the command (to rerun the task by hand) and `l` opens
  its log in `$PAGER`.
- Tabs (`t`): which node ran how many tasks of each arm, and the campaign's local schedules.
- `s` runs `scut submit` (or, on your own machine, a local run that carries on after you
  quit), and `c` runs `scut collect`, each after showing you the command.

It only reads: nothing it shows is stored anywhere but in the campaign's files and Slurm,
so quit and reopen it whenever. On a cluster, run it inside `tmux`. It asks `squeue` once
per refresh (never more often than every 30 s, whatever you press) and `sacct` only about
tasks that have newly gone missing; `--no-slurm` asks neither.

Opening it on a large campaign means reading one `outcome.json` per task, which on a busy
cluster filesystem can take minutes. The table appears as soon as `tasks.json` is read, its
states fill in from the top as the outcomes arrive (a task not read yet says `reading`), and
the summary shows how far the read has got; the counts and the arms' progress come at the end.
A refresh that is still reading when the next one is due is left to finish, not doubled.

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
- **Editor type checking** with ty or pyright is fine; mypy is the one that decides.
- **Dependencies** go through `uv add` (runtime) or `uv add --dev` (tools), which keep
  `uv.lock` in step; never edit the lock file by hand. `wrap.py` takes none, ever.

[CONTRIBUTING.md](CONTRIBUTING.md) has the rules the checks enforce and how releases work;
[the toolchain spec](docs/specs/pedantic-toolchain.md) has why each tool was chosen.
AI agents working *on* scut start from [AGENTS.md](AGENTS.md) (agents *using* scut run
`scut agent-help` instead).

## License

MIT; see [LICENSE](LICENSE).
