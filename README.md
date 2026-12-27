# scut

A tool for researchers whose CV shouldn't read "expert in `sbatch` flags."

`scut` turns a TOML file describing an experiment — inputs, programs, factor levels — into a
Slurm job array, submits it within your quota, captures a structured event stream per run,
and tells you afterwards which node each task actually landed on. You describe the
experiment; it deals with the cluster.

![`scut view` on a campaign of 13,020 tasks: progress per arm, filtering the task table, inspecting one task, and archiving the failed and killed runs](https://raw.githubusercontent.com/k-sidorov/scut/master/docs/_static/view.gif)

```bash
uv tool install scut-cli             # or: pip install scut-cli; the command is `scut`
uv tool install "scut-cli[tui]"      # instead, to also get `scut view` and the build form (Textual)

scut build sweep.toml -Dhere=$PWD    # -> experiments/1/tasks.json, and latest -> 1
scut plan                            # 12 tasks; here is exactly what task 1 will run
scut submit                          # into the queue, within quota
scut status                          # how far along (--watch to keep looking)
scut view                            # the same, full-screen: per arm, per task, live ([tui])
scut nodes                           # which node ran what, recovered from sacct
scut doctor                          # what scut makes of this machine; run it first
```

The package is called `scut-cli` and the command `scut`. Install `scut-cli`, not `scut`: that
name on PyPI belongs to an unrelated project. scut needs Python 3.11 or newer, and installs
into your own account, with no root and no system packages; [installing](https://scut.readthedocs.io/en/stable/install.html)
has the details per cluster (DelftBlue, Monash M3, and what to do if yours is not there).
The full-screen viewer (`scut view`) and the build form are an optional extra, `scut-cli[tui]`,
so that the plain install stays small and fast; without it, `scut status --watch` does the same
in plain text, and `scut build` asks for missing values line by line.

scut runs on Linux: a cluster's login node, or your own Linux machine for local runs. On
Windows, use it over ssh on the cluster, and for local runs inside WSL2; why it does not run
on Windows itself is in [Linux only](https://scut.readthedocs.io/en/stable/linux-only.html).

## Mistakes surface at build, not in the queue

`scut build` writes the whole task list before anything is submitted, and writes none of it if
the experiment does not add up:

- a `${variable}` has no value: every missing one is listed, with its line;
- the input globs expand to no tasks, or two inputs would get the same run name;
- a dependency is missing, or a work tree is not at the version you `expect`;
- a work tree has uncommitted changes, so that no commit would reproduce the campaign
  (`--allow-dirty` records them anyway).

With the `tui` extra, a build with missing values opens a form that runs these dependency
checks and counts the tasks as you type:

![The `scut build` form: it reports a checkout that is past the expected tag and has uncommitted changes, then builds 240 tasks from a clean one](https://raw.githubusercontent.com/k-sidorov/scut/master/docs/_static/build-form.gif)

[Dependencies](https://scut.readthedocs.io/en/stable/dependencies.html) says what is pinned and when it is checked again.

## Documentation

The documentation is at **<https://scut.readthedocs.io/en/stable/>**; it is built from [`docs/`](https://github.com/k-sidorov/scut/tree/master/docs)
in this repository. What is where:

- **Getting started**: [installing](https://scut.readthedocs.io/en/stable/install.html) on a cluster or your own machine;
  [Linux only](https://scut.readthedocs.io/en/stable/linux-only.html), and WSL2 on Windows; [one page per
  cluster](https://scut.readthedocs.io/en/stable/clusters/index.html) (DelftBlue, Monash M3), and what to do if yours is not
  there.
- **Writing an experiment**: [the config](https://scut.readthedocs.io/en/stable/config.html) (inputs, programs, factors,
  products); [variables](https://scut.readthedocs.io/en/stable/variables.html) and their values per cluster;
  [dependencies](https://scut.readthedocs.io/en/stable/dependencies.html), and the halts that keep a campaign on one version;
  [writing a parser](https://scut.readthedocs.io/en/stable/parsers.html).
- **Running it**: [a campaign end to end](https://scut.readthedocs.io/en/stable/campaign.html); [running
  locally](https://scut.readthedocs.io/en/stable/local.html), now or at a set time (use `--nice 10` for background work when runtimes are not measured); [your
  settings and state](https://scut.readthedocs.io/en/stable/user/index.html): alerts (configuring mail, desktop, webhook or
  Slurm notifications in `alerts.toml`) and the registry of campaigns built on a machine;
  [chaining campaigns](https://scut.readthedocs.io/en/stable/chaining.html) (`collect`, `build --extend`); [timing on mixed
  CPU types](https://scut.readthedocs.io/en/stable/timing.html); [handing a campaign to someone
  else](https://scut.readthedocs.io/en/stable/handoff.html); [troubleshooting](https://scut.readthedocs.io/en/stable/troubleshooting.html).
- **Reference**: [what ends up on disk](https://scut.readthedocs.io/en/stable/on-disk.html); [scut and
  Slurm](https://scut.readthedocs.io/en/stable/slurm.html); [the CLI](https://scut.readthedocs.io/en/stable/cli.html) (generated from `scut --help`);
  [the design](https://scut.readthedocs.io/en/stable/design.html); the works the docs cite
  ([`docs/references.bib`](https://github.com/k-sidorov/scut/blob/master/docs/references.bib)).

AI agents operating scut run `scut agent-help`, the manual versioned with the binary.

## Why it is built this way

The design, and why scut rather than [mzn-bench](https://github.com/MiniZinc/mzn-bench),
[Row](https://row.readthedocs.io/) or [copperbench](https://github.com/tlyphed/copperbench),
is in the documentation's [Design](https://scut.readthedocs.io/en/stable/design.html) page. In short, it refuses to get four
things wrong, each of which once cost a real result and each pinned by a test in
`tests/test_invariants.py`:

1. **An instance's arms stay together**: same array, same submission, mostly the same node.
2. **Two runs can never share a directory.**
3. **The filesystem is the database, one file per fact**: a rerun never overwrites a previous one,
   and an NFS hiccup costs one run's record, not the campaign.
4. **A killed run keeps its data.**

## Status

scut is at 0.x: usable, and the interface may still change before 1.0. It was extracted from a
working four-script harness and has been run on DelftBlue (TU Delft) and Monash M3.

## Citing

If you use scut in published work, please cite the software, until a paper about it is
published (this section will then point to the paper). The recommended citation is the
archived record on 4TU.ResearchData:

> Sidorov, K. (2026). *scut – a command-line tool that turns a TOML experiment description into Slurm job arrays, submits them within quota and records per-run results*. 4TU.ResearchData. <https://doi.org/10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60>

```bibtex
@software{sidorov_scut,
  author    = {Sidorov, Konstantin},
  title     = {scut – a command-line tool that turns a TOML experiment description into Slurm job arrays, submits them within quota and records per-run results},
  year      = {2026},
  publisher = {4TU.ResearchData},
  doi       = {10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60},
  url       = {https://doi.org/10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60},
}
```

That DOI always resolves to the latest version. To cite the exact version you used, take the
version-specific DOI from the record page (`scut --version` shows which release you have):
`0.8.0rc1` is [10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60.v1](https://doi.org/10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60.v1). Reports of results should name the version
either way.

## Development

**[uv](https://docs.astral.sh/uv/) is the only prerequisite.** It provides Python (3.11 or
newer), the virtualenv, the dev tools and the lock file; you never need `pip` or a system
Python for scut itself.

```bash
git clone https://github.com/k-sidorov/scut && cd scut   # a full clone: the version comes from its tags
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

[CONTRIBUTING.md](https://github.com/k-sidorov/scut/blob/master/CONTRIBUTING.md) has the rules the checks enforce and how releases work.
AI agents working *on* scut start from [AGENTS.md](https://github.com/k-sidorov/scut/blob/master/AGENTS.md) (agents *using* scut run
`scut agent-help` instead).

## License

MIT; see [LICENSE](https://github.com/k-sidorov/scut/blob/master/LICENSE).
