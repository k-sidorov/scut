# Changelog

All notable changes to scut, newest first. Versions come from git tags (see
[CONTRIBUTING.md](https://github.com/k-sidorov/scut/blob/master/CONTRIBUTING.md)); the
format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Versions before 0.8.0 were not published: their history is in git.

## [Unreleased]

### Added

- Single-GPU tasks on Slurm: `[resource_limits] gpus` asks for them (`--gpus-per-task`).
- `[slurm] max_running` caps how many of a campaign's tasks run at once. GPU campaigns
  that set none run at most 8.
- `[postprocess] partition` and `gpus` say where the job at the end goes. A GPU campaign
  must set `partition`.
- A wrapper that never starts on a node now leaves the task `failed`, with a
  `wrapper.unstarted` alert, instead of `submitted`.
- Each run of a GPU task records its GPU's name and UUID in `outcome.json`, and
  `scut nodes` lists them.
- `scut doctor` shows each partition's GPUs, where Slurm says.
- A new example, `examples/nbody-gpu`.

### Changed

- `scut build` warns about `[resource_limits]` keys it does not read.

## [0.8.1] - 2026-12-27

### Added

- On a local host, `scut doctor` reports capacity, scheduling prerequisites and user slice limits.
- On Slurm, scut reports tasks that exited 0 although Slurm ended a step of their job
  `OUT_OF_MEMORY`, as when a child of the program is OOM-killed and the program survives.
  They stay `done` and keep their products. `scut status` counts them, the end-of-campaign
  job records them in `slurm_steps.json`, and its alert lists them.
- `scut status` says what is happening now, and `scut status --watch` keeps saying it,
  refreshing in place with a bounded load on Slurm and on the filesystem.
- `scut view` shows one campaign full-screen and live, with every task in a table and
  operations on a task. It needs Textual, which comes with the optional extra:
  `uv tool install "scut-cli[tui]"` or `pip install "scut-cli[tui]"`.
- `scut build` asks for missing `${variables}` in a form (with the `tui` extra), with a
  live preview of the files each glob matches, the tasks they make, and what each
  dependency check will find; `-i` shows it even when nothing is missing.

## [0.8.0] - 2026-12-18

The first public release, on PyPI as `scut-cli` (the command is `scut`). It has the same
code as the release candidate `0.8.0rc1`; what it adds is public-facing: the PyPI package,
the documentation on Read the Docs, and the citation metadata.

### Added

- Publication: the package on PyPI as `scut-cli`, the documentation on Read the Docs, a
  `CITATION.cff`, and a Citing section in the README and the docs, pointing to the archived
  software on 4TU.ResearchData.
- `scut abort` cancels a campaign's Slurm arrays and records that it was aborted.
- A `[postprocess]` command runs once a campaign has finished. Every campaign now ends with a
  summary job (`summary.json`), which can be turned off with `[postprocess] summary = false`.
- A `campaign.started` alert, sent when the first task of a campaign starts running on Slurm.
- `[slurm]` and `[resource_limits]` are optional for campaigns that only run locally.
- A beginner guide to running a first experiment locally, and a postprocess script (a CSV,
  written on several CPUs) in the `pi-array` example.
- `scut doctor --json` keeps each command's raw output and can replay it.

### Changed

- A task that Slurm requeues keeps each attempt (`attempts/<n>`), and scut says that it
  restarted. Detecting the requeue itself was dropped: only the archival is kept.
- `scut nodes` derives a task's instance from its id minus the program and variant.
- Output files of a campaign's runs are read several at a time, one reader per CPU of the job.
- `scut doctor` is quieter on M3, and shows node kinds only where you may run.
- The documentation and the README install from PyPI instead of a git URL.

### Fixed

- A read that fails once in the wrapper (a stale NFS handle, say) no longer halts the campaign
  or kills the wrapper without an `outcome.json`: such reads are tried again.
- `scut submit --local --postprocess` on a campaign copied from another machine reads the run
  directories where they now are, instead of finishing with an empty summary and repointing
  `latest` at it.

[Unreleased]: https://github.com/k-sidorov/scut/compare/v0.8.1...HEAD
[0.8.1]: https://github.com/k-sidorov/scut/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/k-sidorov/scut/compare/v0.7.1...v0.8.0
