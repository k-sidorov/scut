---
id: postprocess
order: 9
group: about
situation: the job that ends a campaign: summary.json and the [postprocess] command
summary: the hook's states in scut status, generations, when it is skipped, running it again
---
# The postprocess hook

Every campaign ends with this job (`summary.json`, then the command if any); `scut status`'s
header says where it is: `none`, `waiting for the campaign to finish`, `generation N in
flight`, `landed`, `failed` or `skipped`. Nothing needs starting by hand.

- On Slurm it is one more job, queued by the `scut submit` that leaves nothing pending,
  after the arrays still live (`--dependency=afterany`); it keeps one slot of the quota.
  If the quota was full, the log says so: run `scut submit` again later.
- It runs on the campaign's partition unless `[postprocess] partition` says otherwise. With
  `gpus` it must say (a CPU partition, else the job idles a GPU node); naming the GPU
  partition again also needs `[postprocess] gpus`, for a command that computes on one.
- New work (a rerun, `build --extend`) makes `scut submit` cancel a hook that has not
  finished and queue a new one after that work. Never cancel it by hand for that.
- Each run is a generation in `postprocess/<N>/` (`summary.json`, `stdout`, `stderr`,
  `outcome.json`, the command's files); `postprocess/latest`: the newest that succeeded.
  Results are read from there, and no generation is overwritten.
- Its command does not run for a halted campaign, nor one with tasks lacking an outcome
  (what `scancel` leaves): it is `skipped`, and `outcome.json` says why. Report that; do not
  work around it.
- Before the command it asks `sacct` about the steps of the done tasks and writes
  `postprocess/<N>/slurm_steps.json` (`oom`: tasks that exited 0 with an `OUT_OF_MEMORY` step;
  `sacct` not `ok` means it could not read Slurm, which is no all-clear). Its alert then
  lists them. Report them; the tasks stay `done`.
- If it failed, read the generation's `stderr`; once the script is fixed,
  `scut submit [--local] --postprocess` runs it again. It runs only when nothing is pending.
- The hook is queued behind the user's other pending work, so on a busy queue it can start
  hours or days after the last task ended (measured on DelftBlue, 2026-12-05: age priority
  counts from when its tasks ended). `generation N in flight` then means waiting, not
  failure: do not cancel and resubmit it, which resets its age. Tell the user; if they want
  the table sooner, they can copy the campaign dir and run `scut submit --local
  --postprocess` on a machine without Slurm (refused on a login node).
- Write the command so it works where the campaign was run and on a copy at another path,
  as after a handover: read `${summary_json}` instead of opening run dirs; if it must open
  a run's files, build the path as `${campaign_dir}` plus `run_dir` relative to
  `data["campaign_dir"]` in `tasks.json`, never the recorded absolute `run_dir`, which
  finds nothing on a copy and fails silently. Use no absolute path of the cluster in it,
  and write only into `${postprocess_dir}`.
