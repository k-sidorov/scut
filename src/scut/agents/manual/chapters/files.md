---
id: files
order: 8
group: where
situation: outcomes, logs, events, halts
summary: where each record of a campaign is on disk
---
# Where things are

- Outcome of a schedule: `<version_dir>/schedules/<id>.json`
- Its log: `<version_dir>/schedules/<id>.log`
- Per-task state and timestamps: `tasks.json`
- Per-run output: `run_dir/{stdout,stderr,events/}`, written line by line, so a run killed
  outright keeps what it printed (and has no `outcome.json`). Each event carries `_ts_us`,
  when it was emitted, and the stock parser's also `log_time_us`, when the program logged
  it: both integer microseconds since the Unix epoch
- Per-run outcome (exit code, signal, products, `produced`, the dependency hashes it ran
  with, `halted` or `dependency_changed`, `gpus` for a GPU task, and `wrapper_never_started`
  when the node could not start the wrapper): `run_dir/outcome.json`. Its times, as integer
  microseconds since the Unix epoch: `started_at_us` (wrapper), `program_started_at_us`,
  `program_exited_at_us`, `finished_at_us`;
  time a program by the middle two, not by Slurm's elapsed time, which includes the
  wrapper's dependency checks
- Why a campaign is halted: `<version_dir>/HALTED.json`; earlier, resumed halts:
  `<version_dir>/halts/`
