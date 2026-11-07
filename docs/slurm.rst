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
     - one ``sbatch --array``, of at most 1000 tasks, or the cluster's
       ``MaxArraySize`` (from ``scontrol show config``) if that is smaller.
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
       the signal and written its outcome.
   * - halts (``scut.halt``)
     - checked on the node: ``run_one`` compares the scut it imported with
       the one that submitted, and the wrapper checks declared files before
       the program starts and after it exits.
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
       passes ``--mail-user`` (:doc:`alerts`).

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
