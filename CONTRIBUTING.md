# Contributing to scut

Setting up a checkout is in the README's [Development](README.md#development)
section; agents start from [AGENTS.md](AGENTS.md).

## Versions and releases

The version is derived from git by [hatch-vcs](https://pypi.org/project/hatch-vcs/);
it is not written down anywhere in the tree, and a test fails if it is.

- **A release is an annotated tag on `master`**, and nothing else changes:
  `git tag -a v0.3.0 -m "…" && git push origin v0.3.0`.
- Tags use the `v` prefix and plain `MAJOR.MINOR.PATCH`.
- Feature branches never tag and never bump anything. They get a distinct
  version automatically, e.g. `0.2.1.dev4+g788bee4a0` (4 commits past `v0.2.0`),
  with a `.d<YYYYMMDD>` suffix if built from uncommitted changes.

An editable checkout (`uv sync`, then `uv run scut`) fixes `scut.__version__`
when it was last synced, so it goes stale as you commit. `scut build`
therefore also records `scut_source` (`git describe` of the checkout) in
`tasks.json`, and `scut plan` prints it.

## Checks

One command runs everything CI runs:

```bash
scripts/check        # uv lock --check, ruff format/check, mypy, pytest + coverage
prek install         # once per clone: the fast parts on every commit
```

The tools decide style and catch the mechanical mistakes, so review can be
about behaviour. The rules they enforce:

- **A suppression names its rule and its reason**:
  `# noqa: DTZ005 -- display-only timestamp, local time intended`.
  A bare `# noqa` or `# type: ignore` fails the build (ruff `PGH`, `RUF100`;
  mypy `ignore-without-code` and `warn_unused_ignores`). A config-level ignore
  in `pyproject.toml` gets a comment saying why.
- **`wrap.py` and the stock parsers are stdlib-only and run on Python 3.9.**
  They run under the compute node's own `python3`, not scut's environment
  (see `wrap.py`'s docstring). `tests/test_toolchain.py` rejects a third-party
  import, ruff keeps their syntax at 3.9, and `tests/test_wrap_floor.py` runs
  them under a real 3.9 (`uv python install 3.9` to run it locally).
- **mypy is strict** over `src/scut`. Tests are type-checked but need not be
  annotated. On-disk records are `TypedDict`s in `scut/model.py`; a new
  `tasks.json` field is `NotRequired`, so older files stay readable.
- **The coverage floor (`fail_under`) only goes up.**
- **Tests run as if on a machine without Slurm** (`tests/conftest.py` pins
  `scut.host.has_slurm`), so the suite behaves the same on a login node. A test
  of the Slurm side patches it back itself.
- A new test module goes into the `[[tool.mypy.overrides]]` list in
  `pyproject.toml` (mypy cannot glob top-level module names).
- `ruff format` was applied to the whole tree in one commit; run
  `git config blame.ignoreRevsFile .git-blame-ignore-revs` once so `git blame`
  looks through it.

## Rehearsals on a real cluster

The suite runs as if there were no Slurm, so it cannot catch what only a real
cluster does: which processes a signal reaches, what `sacct` reports, how long
`KillWait` is. A PR that changes **Slurm-specific behaviour** therefore comes
with a *rehearsal*: a fix for a bug seen only under Slurm, a feature that only
means something there, or any change to what runs on a compute node under
sbatch (`submit/slurm.py`, `run_one`, the wrapper's signal handling,
`limits.py`, `nodes.py`).

You do not need a cluster account to write one. You write it; a maintainer
runs it on DelftBlue and posts the result on the PR.

### What a rehearsal is

Two files in the PR, under `rehearsals/<slug>/`:

- **`sweep.toml`**, a scut config that shows the behaviour, with
  `experiment_name = "rehearsal-<slug>"`. Its `[slurm]` `partition` and
  `account` are `${partition}` and `${account}`, filled in by whoever runs it,
  so it is not tied to one cluster.
- **`check.py`**, which decides whether the behaviour was there. It is run
  as `python3 check.py <campaign dir> [<sacct file>]` once the job has left
  the queue. The campaign dir holds `tasks.json`; the sacct file, when given,
  holds the output of
  `sacct -X -P -j <job> -o JobID,State,ExitCode,DerivedExitCode,Elapsed`
  (absent for a local run). It prints one line saying what it found, and
  exits 0 if that is what the change should produce, nonzero otherwise. Its
  docstring says what it shows and what it finds on master instead. Like the
  wrapper, it is stdlib-only and runs on Python 3.9.

A rehearsal must be:

- **Minimal.** scut, `bash` and coreutils; no data, no packages, nothing beyond
  the `python3` the wrapper needs. One task, or as few as show the behaviour;
  1 CPU, about 100 MB, and the shortest time limit that shows it (short jobs
  get backfilled sooner). The input can be the config itself.
- **Unattended.** The queue can take hours, so no step waits for the job to
  start or times anything by hand: the job triggers what is tested itself (the
  program kills its own wrapper, or sleeps past its limit), and `check.py` only
  reads files.
- **Two-sided.** On master, `check.py` exits nonzero, or the config is
  refused because the feature does not exist yet; the docstring says which.
  A rehearsal that passes on master tests nothing.
- **Tried locally** as far as it can be (`scut submit --local`, or
  `src/scut/wrap.py` run directly), and the PR says what that showed.

### Running one

A rehearsal is run so that it cannot disturb other rehearsals or anyone's real
campaigns:

- **In its own directory**, `~/scut-rehearsals/<PR>/`, holding the campaigns
  and a venv.
- **With its own scut**: a venv installed from the PR's head commit, never
  `uv tool install`. A queued job checks the scut and the wrapper that
  submitted it, so installing a branch over your own scut halts every campaign
  you have queued. For the same reason, don't reinstall into a venv whose job
  is still queued. A comparison with master gets a second venv.
- **With its own state**: `export XDG_STATE_HOME="$R/state"` in the shell that
  builds and submits, which sbatch passes on to the job. The branch's scut then
  writes its alert records and registry entry there, not into the store your
  installed scut reads. Your alert config stays shared, so the rehearsal's
  push alerts reach you as any campaign's do; `scut alerts mute` silences one.
- **Cancelled only by job id**, never by user or by name pattern.

Then run `check.py` on each campaign once `sacct` shows its job has ended,
post its line and the `sacct` line on the PR, and remove `~/scut-rehearsals/<PR>/`
once nothing of it is queued. A `scripts/rehearse` that does all of this is
planned.

