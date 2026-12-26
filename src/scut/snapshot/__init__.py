"""One campaign, as it stands right now: what ``status``, ``view`` and ``--watch`` show.

``tasks.json`` records what scut *did* (``pending``, ``submitted``, ...); this
package works out what is *happening*, for display only, and never writes it
back.  Four modules, from the bottom up:

* `scut.snapshot.model`: the dataclasses a snapshot is made of.
* `scut.snapshot.views`: from what was read about one task (its ``tasks.json``
  entry, its ``outcome.json``, ``squeue``, ``sacct``, a local run's
  ``running.json``) to that task's effective state.  Pure, so it is testable
  without Slurm.
* `scut.snapshot.outcomes`: `OutcomeReader` reads the ``outcome.json`` files, in
  task order, and says how far it has got as it goes.
* `scut.snapshot.poller`: `Poller` does the rest of the reading, builds the `Snapshot`, and is
  where the load on a cluster is bounded:

  - **One ``squeue`` per refresh, and never more often than `MIN_INTERVAL`**,
    however often `Poller.refresh` is called: admins watch for tight
    ``squeue`` loops.  ``squeue -r`` lists every array element on its own
    row, so the same call also gives the quota in use (one row per job is
    exactly what ``slurm.current_submitted_count`` adds up from the compressed
    rows).
  - **``sacct`` only for tasks that have newly gone missing**, in one batched
    call, and a terminal row is kept for the session.
  - **``outcome.json`` only for tasks not yet settled**; once found it is kept
    (keyed by the Slurm job id too, so a resubmission is read afresh).  On
    Lustre/GPFS every check is a request to the metadata server, which is
    also why the viewer refreshes in a background thread.

  A campaign that has ended has ``postprocess/<n>/summary.json``, every
  started task's outcome in one file (`scut.postprocess`).  The first refresh
  takes what it holds (`OutcomeCache.seed`), so that a finished campaign is
  shown after two reads, not one per task; what it does not hold is read from
  the run dirs as below.

  Otherwise the first refresh of a large campaign reads one ``outcome.json``
  per task, and on a busy cluster filesystem that took more than 90 seconds
  for one user.  So they are read a few at a time (`scut.products.READERS`):
  each read is mostly a wait for the metadata server.  And `Poller.refresh`
  can hand out partial snapshots while it reads
  (``progress=``), in task order: the viewer draws the top of the table at
  once and fills the rest in as it arrives.  A task whose file has not been
  looked at yet is ``reading``, and `Snapshot.loading` says how far the read
  has got; the counts and the arms wait for the end, since half-read they
  would be wrong.

Effective states, per task:

==============  ==============================================================
``pending``     not started; ``interrupted`` if a local run cut it off
``running``     in ``squeue`` as running, or in flight in a local run
``queued``      in ``squeue`` as pending; `TaskView.detail` says why (Slurm's reason)
``done``        exited 0 (from ``tasks.json``, or its ``outcome.json``);
                `TaskView.oom` if Slurm ended a step of its job
                ``OUT_OF_MEMORY`` although the program survived (`scut.slurm_steps`):
                still ``done``, counted as ``done (N oom)``
``failed``      exited nonzero
``killed``      ended by a signal (``killed_by``)
``missing``     submitted, not in ``squeue``, no ``outcome.json``: the wrapper
                was SIGKILLed (wall time, memory, node failure, ``scancel``).
                ``sacct`` says which: `scut.snapshot.model.MISSING_KINDS`.
``submitted``   submitted, no outcome yet, and Slurm was not asked
``aborted``     given up on by ``scut abort`` (`scut.abort`) before it finished
``reading``     submitted, and its ``outcome.json`` not looked at yet: only in
                a partial snapshot (`Snapshot.loading`)
==============  ==============================================================
"""
