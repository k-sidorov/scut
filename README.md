# scut

A tool for researchers whose CV shouldn't read "expert in `sbatch` flags."

`scut` turns a TOML file describing an experiment — inputs, programs, factor levels — into a
Slurm job array, submits it within your quota, captures a structured event stream per run,
and tells you afterwards which node each task actually landed on. You describe the
experiment; it deals with the cluster.

```bash
uv tool install git+ssh://git@github.com/k-sidorov/scut

scut build sweep.toml -Dhere=$PWD    # -> experiments/1/tasks.json, and latest -> 1
scut plan                            # 12 tasks; here is exactly what task 1 will run
scut submit                          # into the queue, within quota
scut status                          # how far along (--watch to keep looking)
scut view                            # the same, full-screen: per arm, per task, live
scut nodes                           # which node ran what, recovered from sacct
scut doctor                          # what scut makes of this machine; run it first
```

scut runs on Linux: a cluster's login node, or your own Linux machine for local runs. On
Windows, use it over ssh on the cluster, and for local runs inside WSL2; why it does not run
on Windows itself is in [`docs/linux-only.rst`](docs/linux-only.rst).

## Documentation

The documentation is a Sphinx site under [`docs/`](docs/index.rst); build it with
`uv run --group docs sphinx-build docs docs/_build/html` and open
`docs/_build/html/index.html`. What is where:

- **Getting started**: [installing](docs/install.rst) on a cluster or your own machine;
  [Linux only](docs/linux-only.rst), and WSL2 on Windows; [one page per
  cluster](docs/clusters/index.rst) (DelftBlue, Monash M3), and what to do if yours is not
  there.
- **Writing an experiment**: [the config](docs/config.rst) (inputs, programs, factors,
  products); [variables](docs/variables.rst) and their values per cluster;
  [dependencies](docs/dependencies.rst), and the halts that keep a campaign on one version;
  [writing a parser](docs/parsers.rst).
- **Running it**: [a campaign end to end](docs/campaign.rst); [running
  locally](docs/local.rst), including a first small campaign, now or at a set time; [your settings and state](docs/user/index.rst):
  alerts (configuring mail, desktop, webhook or Slurm notifications in `alerts.toml`) and
  the registry of campaigns built on a machine; [chaining
  campaigns](docs/chaining.rst) (`collect`, `build --extend`); [timing on mixed CPU
  types](docs/timing.rst); [handing a campaign to someone else](docs/handoff.rst);
  [troubleshooting](docs/troubleshooting.rst).
- **Reference**: [what ends up on disk](docs/on-disk.rst); [scut and
  Slurm](docs/slurm.rst); the CLI (generated from `scut --help`); [the design](docs/design.rst); the works the docs cite ([`docs/references.bib`](docs/references.bib)).

AI agents operating scut run `scut agent-help`, the manual versioned with the binary.

## Why it is built this way

The design, and why scut rather than [mzn-bench](https://github.com/MiniZinc/mzn-bench),
[Row](https://row.readthedocs.io/) or [copperbench](https://github.com/tlyphed/copperbench),
is in the documentation's [Design](docs/design.rst) page. In short, it refuses to get four
things wrong, each of which once cost a real result and each pinned by a test in
`tests/test_invariants.py`:

1. **An instance's arms stay together**: same array, same submission, mostly the same node.
2. **Two runs can never share a directory.**
3. **The filesystem is the database, one file per fact**: a rerun never overwrites a previous one,
   and an NFS hiccup costs one run's record, not the campaign.
4. **A killed run keeps its data.**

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
