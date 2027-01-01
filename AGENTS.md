# AGENTS.md: working *on* scut

This file is for agents changing this repository. An agent *operating* scut on
someone's experiment needs `scut agent-help` instead (`src/scut/agents/manual/`),
which is a different document for a different job.

## What scut is

A CLI that turns one experiment config (`sweep.toml`) into a campaign of
thousands of short, single-CPU tasks, and runs them as Slurm job arrays (or, on
your own machine, as local processes, optionally at a later time through a
systemd user timer). It records what ran, where, and with what outcome.

Its users are researchers, mostly students, and so are its reviewers. Every
change must still be reviewable by **a student who knows Python but not this
toolchain**. Prefer the plain construct to the clever one, and say *why* in a
comment when the reason isn't visible in the code.

`docs/design.rst` explains the design for humans; read its "four things it
refuses to get wrong" before touching `tasks.py`, `submit/` or `wrap.py`.

## Where it has to work

Design for the most restrictive place scut runs: a shared university Slurm
cluster (DelftBlue is the one it was built on). A design that only works on
your own machine is wrong.

- **The user is an ordinary account reached over ssh.** No root, no system
  packages, no services to install or ask for. What scut needs lives in the
  user's home directory or comes with scut.
- **No daemons.** Nothing scut starts may keep running on a login node once
  the command returns: no server (database, broker, web), no watcher, no
  polling loop. Login nodes are shared, and long-lived processes there get
  killed and reported. Work that has to happen later is done by the next scut
  command (as the alert banner does) or inside a Slurm job.
- **`/home` is NFS, shared by the login and compute nodes.** Creating a file,
  hard-linking it and renaming within a directory are atomic there; appends
  from several hosts, file locks and shared-memory files are not to be
  trusted. So a shared record is one file per item, published by link or
  rename, and an embedded database that relies on file locking does not
  belong there (SQLite's documentation warns against network filesystems,
  and its WAL mode needs all processes on one host).
- **`/scratch` is a parallel filesystem**: fast for large reads and writes,
  slow for many small ones, because every open, stat and write goes through a
  metadata server. Thousands of tasks that each touch many small files, or
  write a little every second, slow the machine for everyone. Keep what scut
  does per task to a few files; node-local `/tmp` is the place for heavy
  temporary I/O.
- **Compute nodes have no network** and their own `python3`, which is why
  `wrap.py` is stdlib-only (see Constraints).
- **The rules are enforced by people who watch.** HPC staff look at CPU
  utilisation, I/O patterns and job counts, and ask about workloads that look
  wasteful, legitimate ones included. scut must never be the reason for that
  question (no busy loops, no `squeue` in a tight loop, the submit quota
  read rather than probed), and should make answering it easy: what ran,
  where, for how long (`scut nodes`, the run dirs).

When a feature seems to need something from this list (a service, a lock on
`/home`, a background process), stop and ask.

### Linux only

scut runs on Linux, and nowhere else: the cluster is Linux, and so is the
machine a local run is meant for. It relies on POSIX in places where the
invariants live: `fcntl` locks on `tasks.json`, a process group per task so a
kill takes everything the program started, SIGTERM forwarded with a grace
period so a killed run keeps its data, argv lists rather than a command-line
string, the `latest` symlink, and systemd for scheduled runs.

So do not add "quick fixes" to make it import or start elsewhere: an
`if sys.platform == "win32"` branch, a fallback for a missing `fcntl`, a
skipped signal. Each would turn a clear refusal into a run that looks fine
and breaks an invariant (a lock that does not lock, a kill with no grace).
The refusal is `scut.entry`, the `scut` command's entry point: it checks
`sys.platform` before `scut.cli` (and so `fcntl`) is even imported, and sends
Windows users to WSL2 and macOS users to #38. It is the one place a platform
is named; keep it importable everywhere. macOS is planned as a whole feature
(#38), not piecemeal. A change for another platform is a design change: stop
and ask.

## Slurm's behaviour: read its documentation first

Anything scut does that depends on what Slurm does (a job state, a field of
`scontrol`, `squeue` or `sacct` output, an environment variable, a signal, a
limit) is written from Slurm's documentation at <https://slurm.schedmd.com/>,
not from memory and not from one machine's output. Memory is how a `None`
that M3 prints for an unset `PreemptTime` got past review once (#86): a
list of "unset" words was written from the ones seen so far.

- **Read the page before coding.** Usually `scontrol`, `squeue`, `sacct`,
  `sbatch`, `slurm.conf` or the topic page (`preempt.html`). Take the keys,
  states and values from there. `scut doctor` shows the Slurm version of the
  machine at hand; the site documents the newest release, so say so when
  that matters.
- **Quote, don't paraphrase, and check that it is a quote.** A fetch tool may
  return a model-written summary of a long page's middle, which is not the
  page: read the part you rely on at its own offset until it is verbatim, and
  say in the commit or PR what you only have second-hand.
- **Say what the documentation does not say.** Often it gives neither a
  format nor what is printed when a value is unset or not applicable. Then
  scut must not guess a list of the placeholders seen (`None`, `N/A`,
  `Unknown`, `(null)`): accept only what the documentation defines (a time
  that parses, a state it names), and treat anything else as no answer.
- **Where it is silent, measure, and write down where.** A fact learnt from a
  cluster goes in a comment or the docs with its date and machine ("measured on
  DelftBlue 2026-11-10"), and a rehearsal (below) is how it is measured; a
  unit test that fakes Slurm's output proves only that the code reads what its
  author imagined.
- **Cite it.** A claim that rests on Slurm's documentation gets an entry in
  `docs/references.bib` (the page, the Slurm version it shows, what was read,
  the date) and `:footcite:p:` where the claim is made, as the Conventions
  below ask for any outside source.
- **A command that can fail is asked again, and its failure is logged.** Do
  not discard the return code and stderr of `scontrol` or `sacct`: a node
  can fail to reach the controller once and succeed a moment later. Retry
  within the time the step has (`KillWait`), and say in the log what was
  answered. The wrapper's reads of files do the same (`READ_ATTEMPTS`).

## Layout

```
src/scut/
  entry.py           the `scut` command: refuses anything but Linux, then runs cli
  cli/__init__.py    argparse, one cmd_* per verb; the only place errors become exit codes
  cli/prompt.py      asking for missing ${name} values at a terminal
  config.py          ${} substitution (resolve -> apply), validation: tomllib dict -> model.Config;
                     ScutError, Refusal
  model.py           the types: TypedDicts for tasks.json, frozen dataclasses for parsed config
  tasks.py           config -> ordered task list (the invariants live here); wrapper argv
  version.py         numbered campaign dirs and the `latest` symlink
  extend.py          `build --extend`: append new inputs to an existing campaign
  dependencies.py    [dependency.*]: fingerprinted at build, checked before anything runs
  halt.py            HALTED.json: what each run checks, the scut fingerprint, resuming
  alerts/            alerts; __init__ lists its modules, bottom up, and re-exports the store's API
    details.py       what each kind says (the typed `detail`); kinds.py: the catalogue
    record.py        `Alert`; store.py: the per-user store; mute.py: muting a campaign
    emitters.py      the alerts scut emits; banner.py: what every command shows
    settings.py      ~/.config/scut/alerts.toml; channels.py: desktop, mail, webhook, command
    delivery.py      pushing, retrying, giving up; messages.py: what a push says
  markup.py          a small document tree (a mail, the doctor's report); writers.py: as text or HTML
  tally.py           numbered tickets on a shared filesystem: which node's task finished last
  submit/slurm.py    quota-aware, block-aligned Slurm array submission (via submitit)
  submit/local.py    the local runner: N at a time, deadline, signal handling
  submit/common.py   the tasks.json lock, atomic persist, starting one wrapper
  systemd.py         `submit --local --at` and `scut schedule`: user timers
  host.py            Slurm machine or not, and what that allows
  selection.py       which tasks someone means: the state tab and the filter
  archive.py         a selection's run directories as a .tgz: to hand over, debug or analyse
  products.py        declared products: `produced`, `scut collect`
  postprocess.py     what runs at the end: summary.json, the [postprocess] command, generations, `latest` (run by submit/slurm.py and submit/local.py)
  nodes.py           which node ran what, from sacct
  doctor.py          `scut doctor`: what scut infers about this machine, read-only
  limits.py          which Slurm limit applies (QOS, association, partition) and why
  snapshot/          a campaign as it stands now: model.py (the types), views.py (a task's state), outcomes.py (reading outcome.json), poller.py (squeue/sacct, bounded load)
  tui/               status --watch (text.py, no Textual) and the Textual screens:
                     app.py (`scut view`, layout in app.tcss) with one screen per file in
                     modals/, form.py (`scut build`'s form); details.py and preview.py hold
                     their logic as plain functions
  wrap.py            the per-run wrapper (see constraints)
  parsers/           the stock parser, loguru_evt
  events.py          emit_event, for experiment programs to import
  agents/            documentation for agents *using* scut:
    manual/          `scut agent-help`: onboarding.md, chapters/, the skill
    briefing.py      `scut agent-help brief`: this checkout's configs, campaigns, alerts
  campaigns.py       the per-user registry of campaigns built here, and their state
tests/
  test_invariants.py the four invariants (docs/design.rst), one test each (or more)
  test_golden.py     the old harness's config must expand exactly as its scripts did
  test_toolchain.py  checks on the repo itself: versioning, stdlib-only, host rules
  test_wrap_floor.py the wrapper under a real Python 3.9
  test_view.py, test_form.py   the Textual screens under Pilot (no terminal)
  conftest.py        pins every test to "no Slurm on this machine"
  fixtures/          sleeper (a test program), products, the golden config, Slurm outputs (qos/)
docs/                the Sphinx site, reStructuredText only; conf.py pins the host
```

## Constraints

Each of these is enforced somewhere; the "by" column says where, so a red
check tells you which one you broke. Do not weaken a check to get past it. If a
constraint is genuinely in the way, stop and ask.

| Constraint | Why | By |
|---|---|---|
| **Tasks are instance-major**, and Slurm chunks are whole per-input blocks | arms of a comparison must share an array and a node pool, or hardware confounds the result | `test_invariants.py` (ordering, chunking) |
| **Run names are unique by construction** (glob-relative path); a collision is refused | naming by stem once overwrote results silently | `test_invariants.py` (names, collision) |
| **The filesystem is the database, one file per fact**; a rerun never overwrites: new numbered dir, `latest` repointed | NFS makes create/link/rename atomic and nothing else; one corrupt file must not take the campaign with it | `test_invariants.py` (reruns) |
| **A killed run keeps its data**: events flushed per line, signals forwarded, wrapper never outlives its program | the runs you most need are the ones killed at the wall clock | `test_invariants.py` (killed run, short run) |
| **`wrap.py` and `parsers/` are stdlib-only and run on Python 3.9** | they run under the compute node's `python3`, without scut installed | `test_toolchain.py`, ruff `per-file-target-version`, `test_wrap_floor.py` |
| **Nothing runs through a shell**: argv lists only | quoting bugs and injection; configs are token lists for this reason | ruff `S602`/`S604`/`S605`, no ignores |
| **`tasks.json` changes are additive**: a new field is `NotRequired` in `model.py`, readers default it | campaigns outlive scut versions | `test_golden.py`, `model.TasksFile` |
| **`submit.slurm.run_one` stays a picklable top-level function** | submitit pickles it to the node | `test_submit.py::test_run_one_is_picklable` |
| **One way of running per machine**: Slurm host → `submit` only; otherwise `--local` only | login nodes are shared; smoke tests belong in the queue | `host.py`, `cli._check_host`, `test_toolchain.py` |
| **The version comes from git tags only**: never write a version, never bump, never tag | concurrent branches must not conflict on it. The one written version is the PyPI alias's own (`alias/pyproject.toml`), which is not scut's | `test_toolchain.py` (dynamic version, no `__version__` literal) |
| **Refactors don't change behaviour** | users depend on exact outputs | the whole suite; golden and invariant tests above all |

Also keep in mind, though nothing checks them:

- **Read-only commands stay read-only**: `plan`, `status`, `collect`, `nodes` never write
  `tasks.json`. Only code that holds the lock (`submit/common.task_lock`) persists it.
  They may write the user's alert store (the banner records schedule alerts and
  acknowledges `info` ones), never a campaign's files.
- **Textual only in `tui/app.py`, `tui/modals/` and `tui/form.py`** (one screen per file;
  `app.py` is orchestration), imported only by the commands that open them: it is an
  optional extra (`scut-cli[tui]`), and `--help` must stay fast.
- **No new runtime dependencies without asking**, and no validation frameworks
  (pydantic, attrs, ...): dataclasses and `TypedDict` are the house style.
- **Docs move with behaviour.** A change visible to users updates the `docs/` page it
  belongs to (the config is `config.rst`, `dependencies.rst` and `parsers.rst`; the
  README is only a landing page), and a new feature gets a page or a section. A claim
  that rests on someone else's measurement or documentation cites it: an entry in
  `docs/references.bib`, `:footcite:p:` where it is made, and `.. footbibliography::` at
  the foot of the page. A change
  visible to agents operating scut updates the chapter it belongs to under `agents/manual/`,
  within the budget `test_agent_help.py` sets (which also changes the manual's hash,
  so installed skills report themselves stale; that is intended).

## Tools

Use **uv** for everything; never `pip`, never a bare `python` outside the venv.

```bash
uv sync --locked                 # set up or refresh .venv
scripts/check                    # the definition of done; run before you say you're done
uv run --locked pytest tests/test_x.py -k name   # a focused run while iterating
uv run --locked ruff format      # then ruff check --fix for the fixable lints
uv run --locked mypy             # strict; config in pyproject.toml
uv run --locked vulture          # dead code in src/; tests don't count as uses
uv run scut …                    # the CLI from this checkout
```

- Do not run `SCUT_SYSTEMD_TESTS=1` tests unless asked: they install real
  systemd user units on the machine.
- `uv add` / `uv add --dev` for dependencies; never edit `uv.lock` by hand.
- Do not push, tag, or rewrite pushed history unless asked.

## Conventions

- **Style is ruff's.** Format with `ruff format`; don't argue with it in code. The rule set
  is explicit in `pyproject.toml`; don't add `ALL` and don't widen ignores.
- **Suppressions name the rule and the reason**:
  `# noqa: PTH111 -- Path() would turn ./prog into prog`. A bare `# noqa` or
  `# type: ignore` fails the build. Prefer fixing over suppressing; for types, narrow
  (`assert x is not None  # noqa: S101 -- narrowing`) rather than ignore.
- **Dead code is deleted**, not kept for its tests: vulture scans `src/` only, so a function
  only `tests/` call is reported. If a finding is a dynamic use (a framework callback, a
  field other scut versions read), add the name to `[tool.vulture] ignore_names` in
  `pyproject.toml` under a comment that says who uses it; never to get past a real finding.
- **Types**: strict mypy over `src/`. `dict[str, Any]` appears only at the `tomllib`
  boundaries: `config.validate`, and `agents.briefing.read_unresolved` (a config read
  without its values, for the briefing only); past them, use `model.Config`/
  `ProgramSpec`, and for `tasks.json` the `Task`/`TasksFile` TypedDicts. Slurm settings are read through
  `submit.slurm.slurm_spec`.
- **`TypedDict` or dataclass**: a `TypedDict` only for a JSON document whose format is a
  contract (read by `wrap.py`, by other scut versions, by users' scripts) and whose fields
  are changed in place: today, `tasks.json`. Those all live in `model.py`. Everything
  else is a frozen dataclass: a value with a method or property, one built in one place
  from untyped input, one a function returns. A stored dataclass has `to_json`/`from_json`
  beside it that keep unknown fields (`alerts.Alert`). Quick test: a function that
  switches on one of the value's fields wants to be a method, so it's a dataclass.
  `test_toolchain.py` checks the mechanical half: `TypedDict`s only in `model.py`, every
  `@dataclass` frozen. The `model.py` docstring has the longer reasoning.
- **A type a reader has to decode is a dataclass instead.** A tuple of three or more
  (`tuple[str, dict[str, str], Path]`), or generics nested three deep
  (`Iterator[tuple[str, dict[...]]]`), becomes a small frozen dataclass whose fields
  have names and `#:` comments, as clippy's `type_complexity` would have it.
  `test_toolchain.py` checks every annotation under `src/`, with no exceptions.
- **No guessing what untyped data means from its shape.** `isinstance(value, dict)` /
  `isinstance(value, list)` over the values of a `dict[str, Any]`, to decide how to show
  or use them, hides what each case stands for: the reader cannot tell which fields are
  counts, which are run dirs, and which are something nobody meant to handle. Give the
  data a type instead: a frozen dataclass per variant whose fields say what they are, and
  a method on it for what is done with them (`alerts.CampaignFinished.lines` renders the
  counts it knows it has). JSON becomes such a type once, in its `from_json`, which may
  check types to be lenient with records other scut versions wrote; past that, code
  calls methods. A record of a variant this scut does not know is its own type too
  (`alerts.UnknownDetail`), not a fall-through branch.
- **Errors**:
  - `raise ScutError("one line that says what and why")` when scut cannot go on.
    Inside an `except`, add `from e` if the original adds detail, `from None` if the
    message already says it all (ruff `B904` insists on one).
  - `raise Refusal(message, remedy)` when scut *declines* a request and can say what to do
    instead; `--json` callers get both as fields.
  - Never `sys.exit` in library code: `cli.main` turns errors into a return code, and only
    the entry points (`cli/__main__.py`, `wrap.py`'s `__main__`) exit.
- **Paths**: `pathlib`, except where `Path()` would change meaning (completion text, a
  user's glob, `./prog`): keep the string and say why in the `noqa`.
- **Imports**: absolute across packages (`from scut.config import …`), relative within one
  (`from .common import …`). Lazy imports are allowed, to keep `scut --help` fast.
- **Time**: aware datetimes via `scut.clock` (`now()`, `iso()`); ruff `DTZ` flags naive ones.
- **Subprocesses**: argv lists, an explicit `check=`, and `capture_output=True` where the
  output is read.
- **Comments and docstrings** explain *why*: the bug a line prevents, the measurement that
  justified it. Module docstrings carry each module's design rationale; keep them true
  when you change the module. No numpy/google docstring sections.
- **Logging**: loguru in scut proper (`logger.info/warning/error`); `wrap.py` only prints
  to stderr, since it has no dependencies.

## Testing your change

- `scripts/check` must pass. It includes `filterwarnings = error` (an unclosed file or a
  `DeprecationWarning` fails the suite) and a coverage floor that only goes up.
- **Add a test with the change**, next to its neighbours: invariants in
  `test_invariants.py`, repo-level rules in `test_toolchain.py`, behaviour in the
  module's own test file. A bug fix starts with a test that fails without it.
- **Don't edit `test_golden.py` or `test_invariants.py` to make them pass.** They pin
  behaviour users rely on; if one fails, the change is what's wrong (or ask).
- **Tests must not depend on the machine.** `conftest.py` makes every test see "no
  Slurm"; a test of the Slurm side monkeypatches `host.has_slurm` to `True` itself. Fake
  `subprocess.run` for `sbatch`/`squeue`/`sacct`; never submit anything for real.
- **Signal and timing tests are where flakes live.** Under the local runner a program
  gets SIGTERM twice (to its process group, and forwarded by the wrapper), and test
  programs must tolerate that (see `fixtures/sleeper/sleeper.py`). If a test fails once
  in N runs, find the race; don't add sleeps or retries.
- A new test module goes into the `[[tool.mypy.overrides]]` list in `pyproject.toml`.
- To prove a check works, break the thing it guards once, watch it fail, and revert.

## Rehearsing on a real cluster

A PR that changes Slurm-specific behaviour comes with a rehearsal: a scut config
and a check under `rehearsals/<slug>/` that a maintainer runs on DelftBlue.
[CONTRIBUTING.md](CONTRIBUTING.md#rehearsals-on-a-real-cluster) says when one
is needed, what it consists of, and how it is run without disturbing anyone's
campaigns. As an agent, write it and try it locally as far as you can; never
submit it yourself unless the user asks you to, and then follow "Running one"
there exactly.

## Commits

One logical change per commit, `scripts/check` green at each. The subject says
what changed in the imperative ("Raise ScutError directly; remove die()"); the
body says why, and anything a reviewer could not tell from the diff. No version
bumps, ever (see Constraints).
