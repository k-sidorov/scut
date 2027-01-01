# Contributing to scut

Setting up a checkout is in the README's [Development](README.md#development)
section; agents start from [AGENTS.md](AGENTS.md).

## Versions and releases

The version is derived from git by [hatch-vcs](https://pypi.org/project/hatch-vcs/);
it is not written down anywhere in the tree, and a test fails if it is.

- **A release is an annotated tag on `master`**, and nothing else changes:
  `git tag -a v0.3.0 -m "…" && git push origin v0.3.0`.
- Tags use the `v` prefix and plain `MAJOR.MINOR.PATCH`, or `MAJOR.MINOR.PATCHrcN`
  for a release candidate (`v0.8.0rc1`; no dash, so that the tag is the version).
- Feature branches never tag and never bump anything. They get a distinct
  version automatically, e.g. `0.2.1.dev4+g788bee4a0` (4 commits past `v0.2.0`),
  with a `.d<YYYYMMDD>` suffix if built from uncommitted changes.

### Publishing

A pushed tag publishes (`.github/workflows/release.yml`); nobody uploads by hand,
and there is no API token. The package is `scut-cli` on PyPI, and the command it
installs is `scut`. The docs are built by Read the Docs from `.readthedocs.yaml`.

1. Move the release's entries in `CHANGELOG.md` under its version, and merge that
   to `master` with `scripts/check` green.
2. Tag a release candidate, `git tag -a v0.9.0rc1 -m "…" && git push origin v0.9.0rc1`.
   It goes to TestPyPI only (the release tag goes there too, before PyPI). Install it in a clean environment
   (`pip install --index-url https://test.pypi.org/simple/ --extra-index-url
   https://pypi.org/simple/ scut-cli`), run `scut --help`, and look at the project
   page. A change after that means a new `rc`; a tag is never moved.
3. Tag the release, `v0.9.0`, on the same commit. It is uploaded to TestPyPI, and
   then the `pypi` environment waits for a reviewer to approve the upload to PyPI;
   look at the TestPyPI page before approving.
4. Check `pip install scut-cli==0.9.0` in a fresh environment, and that the
   documentation's `stable` version is the new one.
5. Deposit the release (its snapshot and the tag) on 4TU.ResearchData, so that the
   DOI in the README and `CITATION.cff` has a version for it.

PyPI never lets a file be replaced, and a version number can be used once. A mistake
in a published release is fixed by the next patch version, and the broken one is
*yanked* on PyPI so that installers skip it.

### The `scut` alias

`alias/` is the source of the `scut` package on PyPI, which only depends on `scut-cli` and
declares its command. It is not part of a release: the dependency is unpinned, so a new
`scut-cli` needs nothing here. Upload it again only if the alias itself changes (the command's
entry point, the extras, the supported Python), after raising the version in
`alias/pyproject.toml`, with an API token limited to the `scut` project:

```bash
uv build alias --out-dir dist/alias
uv publish dist/alias/*             # token in UV_PUBLISH_TOKEN; revoke it afterwards
```

An editable checkout (`uv sync`, then `uv run scut`) fixes `scut.__version__`
when it was last synced, so it goes stale as you commit. `scut build`
therefore also records `scut_source` (`git describe` of the checkout) in
`tasks.json`, and `scut plan` prints it.

## Checks

One command runs everything CI runs:

```bash
scripts/check        # uv lock --check, ruff format/check, mypy, vulture, pytest + coverage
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
  so it is not tied to one cluster. One
  `-D` goes to every rehearsal submitted together, so `${partition}` always
  means a CPU partition; tasks that need a GPU take `${gpu_partition}`.
- **`check.py`**, which decides whether the behaviour was there. It is run
  as `python3 check.py <campaign dir> [<sacct file>]` once the job has left
  the queue. The campaign dir holds `tasks.json`; the sacct file, when given,
  holds the output of
  `sacct -X -P -j <jobs> -o JobID,State,ExitCode,DerivedExitCode,Elapsed`
  (absent for a local run), for every job of the campaign: the arrays of its
  tasks and the jobs of its end-of-campaign hook, which every campaign has. A
  check that judges the tasks' jobs picks them by the `slurm_job_id` of the
  tasks in `tasks.json`. It prints a line saying what it found (and, if
  there are several, one per problem), and
  exits 0 if that is what the change should produce, nonzero otherwise. Its
  docstring says what it shows and what it finds on master instead. Like the
  wrapper, it is stdlib-only and runs on Python 3.9.

A rehearsal must be:

- **Minimal.** scut, `bash` and coreutils; no data, no packages, nothing beyond
  the `python3` the wrapper needs. One task, or as few as show the behaviour;
  1 CPU, about 200 MB, and the shortest time limit that shows it (short jobs
  get backfilled sooner), but at least 3 minutes: Slurm signals SIGUSR2 90 s
  before the limit, and a 2-minute job was failed by it at start-up (see
  `rehearsals/kill-wrapper/sweep.toml`). The input can be the config itself.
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

`scripts/rehearse.py` does this for a maintainer, from a checkout on the login
node (`module load 2026 cpu python` first, for a `python3` >= 3.9):

```bash
uv run scripts/rehearse.py submit <PR> --against master -Dpartition=… -Daccount=…
# log out; once sacct shows the jobs have ended:
uv run scripts/rehearse.py check <PR> [--comment]
uv run scripts/rehearse.py clean <PR>
```

`submit` runs the rehearsals the PR adds or changes (`--only <slug>…` names
them, `--all` takes every one), each in `~/scut-rehearsals/<PR>/`, so that it
cannot disturb other rehearsals or anyone's real campaigns:

- **With its own scut**: a venv per side (the PR; and, with `--against`,
  master, which runs the PR's rehearsal to show it fails there), installed
  from a commit and never reinstalled. Never `uv tool install` a branch: a
  queued job checks the scut and the wrapper that submitted it, so installing
  a branch over your own scut halts every campaign you have queued.
- **With its own state**: `XDG_STATE_HOME` points into the run's directory, and
  sbatch passes it on to the job, so the branch's scut writes its alert records
  and registry entry there, not into the store your installed scut reads. Your
  alert config stays shared, so the rehearsal's push alerts reach you as any
  campaign's do; `scut alerts mute` silences one.
- **Quiet when it is many**: one rehearsal's campaigns push alerts (and Slurm
  mail) as any campaign's do, but with several (`--all`, or a PR that changes
  a few) each campaign is muted (`scut alerts mute`, between build and submit,
  so nothing pushes before it holds). The alerts are still recorded. Change
  it with `--alerts` or `--no-alerts`.
- **Cancelled only by job id**, by you: the script never cancels anything.

`check` makes one `sacct` call, and exits with status 3 ("check again later") if
a job has not ended. Otherwise it runs each `check.py`, prints a Markdown table
and exits 0 only if every PR-side check passed and every master-side one failed
or was refused at build; `--comment` posts it on the PR with `gh`. `clean`
removes the directory once `squeue` lists nothing of it.

As an author, `uv run scripts/rehearse.py local <slug>` runs a rehearsal with
your checkout's scut through `scut submit --local`, and then its `check.py`
without a sacct file: that is the "tried locally" step. A rehearsal that is only
about Slurm may fail there; its docstring says so.
