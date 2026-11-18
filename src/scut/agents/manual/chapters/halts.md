---
id: halts
order: 6
group: happened
situation: a campaign halted
summary: HALTED.json, what to tell the user, and how a campaign resumes
---
# Halted campaigns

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
