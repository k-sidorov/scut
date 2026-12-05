==============
scut and Slurm
==============

scut is a thin layer over Slurm: every scut concept is one Slurm mechanism,
used in a particular way. This page says which, so that someone who knows
Slurm can predict what scut will do on their cluster, and someone who does
not can read ``squeue`` and ``sacct`` while a campaign runs. What differs
between clusters is on each cluster's page (:doc:`clusters/index`); this
page holds only what holds everywhere.

The mapping
===========

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - scut
     - Slurm
   * - a campaign (one ``tasks.json``)
     - one or more job arrays, submitted over one or more ``scut submit``
       runs. scut keeps the record; Slurm knows only the arrays.
   * - a task
     - one array task. The job runs submitit's ``run_one``, which starts the
       wrapper (``wrap.py``) under the ``python3`` recorded at build, which
       runs your command.
   * - an input's block (its arms, adjacent)
     - contiguous indices of one array. A batch is cut at a whole block, so
       an input's arms are never split across two arrays, except when the
       quota left is smaller than one block (then the batch is cut where the
       quota ends, rather than submitting nothing).
   * - a batch
     - one ``sbatch --array`` of at most ``[slurm] array_size`` tasks
       (scut's default: 1000), fewer where the cluster's limits or the quota
       left are lower (:ref:`array-size`).
   * - the quota, and the budget of one ``scut submit``
     - the submit limit that applies to your jobs (below), minus your jobs
       already pending or running, counted from ``squeue --me``, with a
       pending array remainder (``123_[40-999]``) counted by its range,
       since each array task counts as a job.
   * - ``[resource_limits]``
     - ``--time`` (``time_limit_minutes``), ``--cpus-per-task`` (``cpus``),
       ``--mem-per-cpu`` (``mem_per_cpu``), and always ``--ntasks=1``.
   * - ``[slurm]``
     - ``partition`` → ``--partition``; ``experiment_name`` names each
       array ``--job-name=<experiment>-v<campaign>:<first>-<last>/<total>``
       (``lift-v3:1-1000/6000``), which ``squeue``, ``sacct`` and Slurm's mail
       show; when set, ``account`` → ``--account``, ``qos`` → ``--qos`` and
       ``constraint`` → ``--constraint``. Without ``account``, Slurm charges
       your default account, and scut reads that account's limits.
   * - task status ``submitted``
     - the array task is pending, running, or finished but not yet seen:
       a finished task moves to ``done`` or ``failed`` at the next ``scut
       submit`` (in ``tasks.json``) or ``scut status`` (on screen), from the
       run's ``outcome.json``, not from Slurm.
   * - ``done`` / ``failed``
     - the program's exit code, in ``outcome.json``. Slurm's state agrees:
       when the program exits non-zero, or the run halts, ``run_one`` raises,
       so Slurm records the array task ``FAILED`` (and its failure mail can
       fire); the wall limit is ``TIMEOUT``, after the wrapper has forwarded
       the signal and written its outcome (see "At the time limit" below).
   * - halts (``scut.halt``)
     - checked on the node: ``run_one`` compares the scut it imported with
       the one that submitted, and the wrapper checks declared files before
       the program starts and after it exits.
   * - ``scut abort``
     - ``scontrol update JobId=<array> MailType=NONE``, then ``scancel`` of the
       arrays that still have a ``submitted`` task: one id per array, not per
       task. Tasks still queued or running become ``aborted``, and the campaign
       gets an ``ABORTED.json`` (see "Giving up on a campaign" below).
   * - ``scut nodes``
     - ``sacct``'s ``JobID``, ``NodeList``, ``State`` and ``Elapsed``, and
       each node's features from one ``sinfo -N`` call.
   * - "one way of running per machine"
     - ``sbatch`` on ``PATH``: with it, tasks go to Slurm only; without it,
       only to ``scut submit --local``.
   * - alerts
     - the last task of an array, or of the campaign, reports it from the
       node (numbered ticket files under ``finished/``), and mails it with
       ``[mail]``. Slurm's own mail is off unless ``[slurm] mail`` in
       ``alerts.toml`` asks for it: ``--mail-type=FAIL`` for ``"failures"``,
       ``END,FAIL`` for ``"all"``, never for a muted campaign. scut never
       passes ``--mail-user`` (:doc:`user/alerts`).

Giving up on a campaign
=======================

A campaign whose failures say something is wrong, and whose fix means starting
over, is ended with ``scut abort`` instead of ``scancel``::

   scut abort --reason "solver segfaults on every setB instance"

It cancels the campaign's arrays and nothing else on your account, and
records what happened:

- What had finished before keeps its result: ``done`` and ``failed`` tasks
  are untouched, and a task whose ``outcome.json`` was already written is
  settled from it first. The failures that made you abort are still there to
  investigate.
- Every task that was queued, running or not yet submitted becomes
  ``aborted``. A running task gets ``SIGTERM``, which reaches its program as at
  the time limit (see below), so it keeps its ``outcome.json`` (``signal``
  15) and whatever it had written; the abort does not wait for that, and
  ``scut nodes`` shows how it ended.
- ``ABORTED.json`` in the campaign's directory says when, where, which arrays
  and why (``--reason``). ``scut submit``, a scheduled local run and
  ``scut build --extend`` refuse the campaign from then on, and ``scut status``
  says so. An aborted campaign is not resumed: ``scut build`` a new one (the
  old directory stays, as every campaign does).
- Slurm is asked first to send no mail about these arrays, so that one abort is
  not a mail per array. A cluster that does not allow changing a job's mail type
  gets a warning, and the arrays are cancelled all the same.

``scut abort --dry-run`` lists what it would cancel and changes nothing. If
``scancel`` fails and the arrays are still in the queue, nothing is recorded
and ``scut abort`` again is the retry. It refuses on a machine without Slurm: a
local run stops with Ctrl-C, a scheduled one with ``scut schedule cancel ID --stop``.

At the time limit
=================

How a run ends
--------------

A run that reaches its time limit ends the same way under Slurm and on your
own machine: ``SIGTERM``, a grace period, then ``SIGKILL``.

- Under Slurm, ``SIGTERM`` comes at ``time_limit_minutes``, and the grace
  period is the cluster's ``KillWait`` :footcite:p:`slurm-conf`: 120 s on
  DelftBlue, 30 s by default; ``scut doctor`` shows it, beside the other
  settings that decide the end of a job, and the shortest time limit of which
  it is at most a fifth (10 min on DelftBlue): below that, a run killed at its
  limit spends a large share of its time waiting to be killed. A time limit is
  whole minutes, and one asked for in seconds is rounded up to the next
  minute :footcite:p:`slurm-sbatch`, so no job is given less than one. Slurm sends
  it only to the process ``srun`` started, at least on DelftBlue, where none of
  that process's children got it (:doc:`clusters/delftblue`). Under scut that
  is submitit's Python, running ``run_one``, and submitit's handler only logs
  it; so ``run_one`` starts the wrapper in a process group of its own and
  passes ``SIGTERM`` on to that group. ``scancel`` most likely reaches the run
  the same way.
- Under ``scut submit --local``, it comes at ``--until`` or when you stop the
  run, to the task's process group, and the grace period is 30 s (:doc:`local`).

Either way the wrapper forwards ``SIGTERM`` to your program, so it may get it
twice, and must survive that. Once the program has exited, the wrapper still
needs a few seconds of the grace period: it hashes the declared dependencies
again and writes ``outcome.json``. The run is then ``failed``, with ``signal``
15 in its outcome, and on Slurm ``sacct`` says ``TIMEOUT``. If even ``SIGKILL``
comes first, the run dir's ``stdout``, ``stderr`` and events still hold every
line written before it, since all three are flushed per line.

**For anything you measure, give the program a time budget of its own**, below
``time_limit_minutes`` (a solver's ``--timeout``, say), and treat the time limit
as a safety net. A Slurm job's clock starts when the job does, and the program
starts later by however long the job takes to get there: on DelftBlue, under a
busy home directory, that was anywhere from one minute to over four within one
campaign. A cutoff by the time limit therefore gives each task a different
amount of time; the program's own budget gives each the same.

**Leave a margin between the two.** Set ``time_limit_minutes`` a few minutes
above the program's budget, so that a slow start (a busy shared filesystem,
imports, the job's own start-up) and the program's own wrap-up do not reach
the limit. Five minutes per run has been enough on DelftBlue for campaigns
that went into papers; for short runs, a margin of 20% or more is a
reasonable start. A program whose budget equals ``time_limit_minutes`` will be
cut off by Slurm rather than stop on its own, sooner or later. scut does not
check this for you yet (`#60 <https://github.com/k-sidorov/scut/issues/60>`_).

Cleaning up before the end
--------------------------

A program that needs time to finish properly (to close a large archive, or
post-process a partial result) does it on ``SIGTERM``, within the grace period.
When the program cannot do that itself, a small script around it can:

.. code-block:: bash

   #!/bin/bash
   # On SIGTERM: stop the solver so it closes its output, then post-process.
   solver --out result.tar.gz "$@" &
   pid=$!
   trap 'kill -TERM "$pid"; wait "$pid"' TERM   # pass it on, let it finish
   wait "$pid"
   summarise result.tar.gz > summary.json

Finish well within the grace period: 30 s is the safe assumption anywhere,
since that is both Slurm's default and the local runner's. Under Slurm the
solver gets ``SIGTERM`` directly as well. Such a run is still not ``produced``:
it was cut off, whatever it saved.

Which limit applies
===================

A Slurm cluster limits how many jobs you may have pending or running
(``MaxSubmit``), how many may run at once (``MaxJobs``), and for how long
each may run (``MaxWall``). Each of these can be set in several places, and
Slurm takes it from the **first** of these that sets it (`Slurm: resource
limits, "Hierarchy" <https://slurm.schedmd.com/resource_limits.html>`__):

1. the partition's QOS, if the partition has one;
2. the job's QOS (1 and 2 swap when the job's QOS has the flag
   ``OverPartQOS``);
3. your association with the account the job is charged to;
4. the partition itself.

A later level does not lower an earlier one: the limit is the first one
found, not the smallest. The one exception is the partition's ``MaxTime``,
which caps the wall time whatever the order, unless the job QOS has
``PartitionTimeLimit``.

The **job's QOS** is the one ``[slurm] qos`` names; else your association's
default QOS; else the only QOS the account allows; else ``normal``, if
allowed (what DelftBlue does). A QOS that requires a reservation is never
assumed. If none of these settles it, scut uses the most conservative value
among the QOS you may use, and ``scut doctor`` says so.

**Worked example, DelftBlue** (``research-eemcs-st``, partition
``compute-p2``, 2026-11-03):

- ``compute-p2`` has no partition QOS, so the job QOS comes first.
- No account has a default QOS, and the account allows ``normal`` and
  ``reservation``; ``reservation`` requires a reservation, so the job QOS is
  ``normal``. Past jobs confirm it.
- ``normal`` sets ``MaxSubmitPU`` 10000. The association sets ``MaxSubmit``
  1000, but comes later: **the submit limit is 10000**, which is why
  campaigns of more than 10000 tasks have been submitted there.
- ``normal`` sets no ``MaxJobsPU`` and no ``MaxWall``, so those come from the
  association: **64 running at once, 5 days per job**.
- ``normal`` has ``DenyOnLimit``: a job asking for more than 5 days is
  rejected at submission, rather than left pending.

``scut doctor`` prints each of these with the level it came from, for each of
your accounts.

.. _array-size:

How large an array is
=====================

Each ``sbatch`` submits one array. Its size is the smallest of:

1. ``[slurm] array_size`` in the config, or scut's default, 1000;
2. the cluster's ``MaxArraySize`` (``scontrol show config``; Slurm's default
   is 1001, as on DelftBlue), since an array's indices run from 0 to
   ``MaxArraySize`` - 1;
3. ``max_array_tasks`` in the cluster's ``SchedulerParameters``, where a site
   sets a lower limit;
4. the quota left (above), rounded down to whole inputs.

The cluster's limits are hard: a larger ``array_size`` is cut to them, not
refused. ``scut submit`` logs which of these decided, and ``scut plan`` shows
how the pending tasks would be cut before anything is queued.

1000 is scut's choice, not a Slurm limit, and a larger ``array_size`` is
allowed. What a larger array costs:

- ``array.finished`` alerts, with their failures per node, and Slurm's own
  mail come once per array (:doc:`user/alerts`), so later, and for more tasks
  at once.
- ``scancel`` of an array cancels all of its tasks.

To vary it between builds without editing the config, write
``array_size = ${slurm_array_size}`` (no quotes: it is a number) and pass
``-Dslurm_array_size=...``.

A requeued task
===============

Some clusters preempt: a job of higher priority takes the node, and Slurm sends
the running task back to the queue (``PreemptMode=REQUEUE``; ``scut doctor``
shows the setting). An operator or you can do the same with ``scontrol requeue``.
Slurm then runs the *same* array task again, with the same job id and the same
arguments, so the second attempt starts in the run directory of the first.
Monash M3 is configured for it (:doc:`clusters/m3`), though a QOS that can
preempt a user's jobs has not been seen there; DelftBlue does not preempt. scut
keeps the data of a requeued task wherever it happens, but nothing more (below).

What scut does, so that a rerun still never overwrites and a killed run still
keeps its data:

- **The first attempt's files are kept.** When ``SLURM_RESTART_COUNT``, which
  Slurm sets in a restarted job, is above 0, ``run_one`` moves what the earlier
  attempt left in the run directory (``stdout``, ``stderr``, ``events/``,
  ``outcome.json`` and the declared products) into ``attempts/<n>/`` before
  the wrapper starts: ``attempts/0`` for the first attempt, ``attempts/1`` for
  the second, and so on. Moving, not copying, so a large product costs
  nothing. The run directory then holds the attempt that ran last, as before,
  and ``attempts/0/outcome.json`` says how the first one ended (``signal`` 15,
  if it had time to write one within ``KillWait``).
- **The run says it was restarted.** The ``outcome.json`` of a restarted
  attempt has ``restarts``, the restart count. A runtime taken from such a run
  is the last attempt's alone; one without ``restarts`` was never interrupted.
  The field is absent, not 0, from a run that was not restarted.
- **That is all scut does for a requeue; it is not full support.** The SIGTERM
  that preemption sends is the one a time limit and ``scancel`` send, and a
  task cannot tell them apart: on M3, ``scontrol show job`` says
  ``COMPLETING`` in all three cases, and never ``REQUEUED``. So the attempt
  that was sent back reports its end like any signalled one, and an array or a
  campaign may be announced finished while that task is still to run; the log
  of the next attempt says so, as a warning. This has not been tested under a real preemption: no cluster scut is used on is
  known to preempt its users' jobs (on M3, no QOS can preempt ``normal`` or
  ``fitcq``), so the only requeue measured is one asked for with
  ``scontrol requeue``.

A job submitted with ``--no-requeue`` is not requeued: Slurm ends a preempted
task as ``PREEMPTED`` (or cancels it), its ``outcome.json`` stays as written,
and the next ``scut submit`` sends it again like any other task without a
product, into the same run directory as a scut rerun does. Nothing in scut
passes that option; ``[slurm]`` has no setting for it yet.

``scut nodes`` reports the node of the attempt that ran last. The nodes of
earlier attempts are in Slurm's accounting (``sacct --duplicates``).

What scut does not hide
=======================

The Slurm specifics are not wrapped in an abstraction of their own: a
scheduler abstraction over one scheduler is a liability. scut chooses the
flags and keeps the record, and everything it does can be followed with
Slurm's own tools: ``squeue --me`` shows the arrays, ``sacct`` their states,
and the ``slurmlogs/`` directory of a campaign each array task's submitit
output. scut does not choose the partition or account for you, does not
retry failed tasks by itself (``scut submit`` resubmits what is ``pending``),
and passes nothing to sbatch that the config does not say, beyond
``--ntasks=1``.

Under the hood: submitit's ``SIGUSR2``
======================================

You do not need this section to use scut: it explains a signal that scut keeps
from your run, and why.

submitit asks Slurm for a warning before the limit: ``SIGUSR2``, 90 seconds
before it (``--signal=USR2@90``), which Slurm may send up to 60 seconds
earlier than asked, to the job's step :footcite:p:`slurm-sbatch`. submitit's
handler for it took it for the timeout of a job it cannot checkpoint, and
ended the job there, 90 to 150 s early, with nothing recorded; a job that got
it before submitit's Python had even started died of it.

**scut keeps it from your run.** It asks for the signal to go to the batch
shell only (``--signal=B:USR2@90``), and the batch script ignores it
(``trap '' USR2``) before it starts ``srun``; on DelftBlue, no process of the
job step then gets anything (:doc:`clusters/delftblue`). ``run_one`` replaces
submitit's handler as well, with one that does nothing, in case the signal
reaches it anyway. Your program starts with ``SIGUSR2`` at its default, as it
would without scut, and the run goes on to its limit.

Keeping it from your program, rather than passing it on, is deliberate:

- **It is not scut's to give.** Its timing is a submitit default, 90 s that can
  be 150 s, the same for every program; a program cannot rely on how much
  warning it gets.
- **It may not arrive.** Which processes of a step get it depends on the
  cluster: on DelftBlue, only the process ``srun`` started, and even that one
  did not always get it. And a job that gets it before submitit's Python has
  started dies of it, which scut can only prevent by keeping the signal from
  the step altogether.
- **The ending you can rely on already exists.** ``SIGTERM`` at the limit
  reaches your program under Slurm and locally alike, with a grace period
  ("At the time limit"); a warning that works under one runner only would be a second, weaker
  contract.

A warning sent by scut itself, at a time you choose before the deadline and in
both runners, is a possible feature (`#66
<https://github.com/k-sidorov/scut/issues/66>`_); say there if you need it.

submitit can also requeue a job on that signal (its ``Checkpointable``). scut
does not use it: scut's programs restart from scratch, so a requeued timeout
times out again. A failed task is rerun by the next ``scut submit`` instead.
(A requeue that Slurm itself decides on is another matter: "A requeued task",
below.)

.. rubric:: Sources

.. footbibliography::
