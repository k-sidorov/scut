=========
DelftBlue
=========

TU Delft's cluster, run by DHPC, and the one scut was built on.
Documentation: https://doc.dhpc.tudelft.nl/delftblue/. Facts below are from
that documentation, read on 2026-11-03, or measured on the machine by the
person named. Variables for a config are on :doc:`../variables`.

.. _DB policies: https://doc.dhpc.tudelft.nl/delftblue/DHPC-Policies/
.. _DB python: https://doc.dhpc.tudelft.nl/delftblue/Python/
.. _DB slurm: https://doc.dhpc.tudelft.nl/delftblue/Slurm-scheduler/
.. _DB accounts: https://doc.dhpc.tudelft.nl/delftblue/Accounting-and-shares/
.. _DB root: https://doc.dhpc.tudelft.nl/delftblue/

Nodes and CPUs
==============

CPU partitions
   ``compute-p1`` (48 CPUs/node) and ``compute-p2`` (64 CPUs/node). The old
   name ``compute`` is being removed (`DB slurm`_).

CPU types within a partition
   One kind per partition: phase 1 and phase 2 nodes (`DB slurm`_).

Selecting a CPU type
   Not needed: the partition chooses it.

Hyper-threading
   Not stated.

GPUs
   ``gpu-v100`` (10 nodes, 4 V100S 32 GB each), ``gpu-a100`` (9 nodes, 4 A100 80 GB
   each) and ``gpu-a100-small`` (slices of 10 GB; 4 hours, one running job per user)
   (`DB slurm`_, read 2026-12-30). Request with ``--gpus-per-task``: "on the GPU
   partitions ``--gpus`` and ``--gres`` are rejected" (`DB slurm`_). A job that asks
   for no GPU is accepted there, with a warning, and gets none (Konstantin, 2026-12-30).
   A batch job's ``--gpus-per-task`` reaches its ``srun`` step (Konstantin, 2026-12-30,
   ``gpu-v100``).

Which card a job got
   Inside a job ``CUDA_VISIBLE_DEVICES`` is 0 whichever card Slurm gave it
   (``SLURM_JOB_GPUS`` 3 on ``gpu012``), and ``nvidia-smi`` shows that card only
   (Konstantin, 2026-12-30).

GPU limits
   ``MaxTime`` 2 days on ``gpu-v100`` and ``gpu-a100`` (``scontrol show partition``;
   Konstantin, 2026-12-30). QOS ``normal`` has no per-user GPU limit; the research
   association's ``gres/gpu=8`` is ``MaxTRES``, which is per job (``sacctmgr``;
   Konstantin, 2026-12-30).

CUDA
   The driver is on the GPU nodes; a program that brings its CUDA libraries, as
   ``cupy-cuda12x[ctk]`` does, needs no module (Konstantin, 2026-12-30, ``gpu-v100``).

Accounts, QOS and limits
========================

How scut reads these is on :doc:`../slurm`. To see your own:

.. code-block:: bash

   scut doctor
   sacctmgr list user $USER withassoc format='user%-20,account%-45,maxjobs,maxsubmit,maxwall,maxtresperjob%-40'

``--account``
   Optional. Without it, jobs go to ``innovation``, the default for every
   NetID. Research accounts (``research-<faculty>-<department>``) are
   requested through the Self Service Portal (TOPdesk) (`DB accounts`_).
   Set ``[slurm] account``, because of the limits below.

QOS
   Jobs run under ``normal`` (``MaxSubmitPU`` 10000, flag ``DenyOnLimit``):
   no account has a default QOS, and jobs without ``--qos`` ran under
   ``normal`` (``sacctmgr``, ``sacct``; Konstantin, 2026-11-03). Also
   allowed: ``reservation``, which has ``RequiresReservation`` and so works
   only inside a reservation DHPC creates. scut never picks it.

Account limits
   Measured with ``sacctmgr list user $USER withassoc`` (Konstantin,
   2026-11-03):

   - ``research-eemcs-st``: MaxJobs 64, **MaxSubmit 1000**, MaxWall 5 days;
   - ``innovation``: **MaxJobs 1**, MaxSubmit 10, MaxWall 1 day. The docs say
     innovation runs "no more than 4 jobs running simultaneously"
     (`DB accounts`_); the live limit is stricter;
   - education: 8 running, 100 queued (`DB accounts`_).

   Under Slurm's hierarchy (:doc:`../slurm`), QOS ``normal``'s 10000
   submitted overrides the association's MaxSubmit, so the submit quota is
   10000 on both measured accounts. Running jobs and wall time come from the
   association.

Partition QOS
   None on ``compute-p2`` (``QoS=N/A``; Konstantin, 2026-11-03).

QOS flags
   Every QOS has ``DenyOnLimit``: a job over a QOS limit is rejected at
   submission, not left pending (``sacctmgr``; Konstantin, 2026-11-03).

Maximum wall time
   120 h for research accounts, 24 h for education and innovation
   (`DB slurm`_, `DB accounts`_).

``MaxArraySize``
   1001, Slurm's default, and no ``max_array_tasks`` (``scontrol show
   config``; Konstantin, 2026-11-07): scut's default of 1000 tasks per array
   fits.

End of a job
============

What Slurm does at a job's time limit (:doc:`../slurm`, "At the time limit"),
from ``scontrol show config`` (Konstantin, 2026-11-09); ``scut doctor``
reports the same settings, on this cluster or any other:

- ``KillWait`` 120 s: from ``SIGTERM`` at the limit to ``SIGKILL``, Slurm's
  default being 30 s :footcite:p:`slurm-conf`;
- ``OverTimeLimit`` 0: no minutes past ``--time``;
- ``ProctrackType`` ``proctrack/cgroup``: a step's processes are tracked by
  cgroup, so none escapes the kill;
- ``JobRequeue`` 1, but ``PreemptType`` unset and ``PreemptMode`` ``OFF``: no
  job is preempted.

Which processes get which signal, from a probe job of bash processes that
trap and log every signal: the one srun started, a child of it in its process
group, and one in a session of its own (Konstantin, 2026-11-10, two jobs, one
with each kind of ``--signal``):

- **At the time limit, only the process srun started gets** ``SIGTERM``,
  twice, and a ``SIGCONT``. The other two got nothing, and ran on until
  ``SIGKILL``: the step ended ``KillWait`` after the limit.
- With ``--signal=USR2@60``, the process srun started got a ``SIGCONT`` in
  the minute before the warning time, and no ``SIGUSR2``, although it did not
  ignore it; the other two got nothing. In #59, submitit's Python, in that
  process's place, did catch ``SIGUSR2``: why the two differ is not known.
- With ``--signal=B:USR2@60``, the batch shell got ``SIGUSR2``, and no process
  of the step got anything.
- With scut passing that ``SIGTERM`` on to its wrapper (#68), the run is told
  and writes its ``outcome.json``, with ``signal`` 15, within seconds, well
  inside ``KillWait``: so for a ``SIGTERM`` sent to the process srun started,
  and for ``scancel`` (Konstantin, 2026-11-11, #68's rehearsal). sacct says
  ``FAILED`` for the first, since the run exits nonzero, and ``CANCELLED`` for
  the second.
- The processes of a step start with ``SIGPIPE`` ignored. Programs started by
  scut's wrapper get it back at its default, which Python's ``subprocess``
  restores.

Software
========

System ``python3``
   3.6.8, too old for the wrapper. ``module load 2026 cpu python`` gives
   3.13 (`DB python`_); :doc:`../install` has the steps.

Python on the V100 nodes
   **The 2025 stack's** ``python/3.11.9`` **dies with** ``Illegal instruction`` on
   ``gpu-v100`` nodes; 3.13.18 of ``2026 cpu`` runs (Konstantin, 2026-12-30). So build
   GPU campaigns with the 2026 stack. A later ``module load`` of something that exists
   only in 2025 swaps the stack back (Gurobi 12.0.0 did), so check ``python3 --version``
   first.

Storage
=======

Home
   30 GB, backed up, shared with compute nodes (`DB policies`_).

Project storage
   For a limited time, on request (`DB root`_).

Scratch
   ``/scratch``, at most 5 TB, cleared regularly, shared with compute nodes
   (`DB policies`_). Copy what you keep (``scut collect``, ``nodes.tsv``)
   elsewhere once a campaign is done.

Per-job local disk
   Not stated.

Rules and behaviour
===================

Login nodes
   "only for setting up and starting your jobs" (`DB root`_).

sbatch requirements
   ``--ntasks`` must be given (measured, issue #10, 2026-10-27). scut always
   passes ``--ntasks=1``.

Slurm mail
   ``--mail-user`` is rejected: "Mail is always sent to the mailbox coupled
   to your TU Delft NetID account". An array sends one "Slurm Array Summary"
   mail, under the job name given at submission; renaming a running job does
   not change it. ``MailProg`` is ``/bin/mail``, and a compute node can send
   mail with it, from your own address (measured, issue #10, 2026-10-27).

Compute-node network
   None (measured, issue #10, 2026-10-27).

Scheduler
   ``SchedulerParameters`` include ``bf_max_job_user=50``: backfill considers
   at most 50 of a user's jobs per pass (``scontrol show config``;
   Konstantin, 2026-11-07). Konstantin has not seen more than about 50 tasks
   of his run at once, below the association's 64; **unconfirmed** whether
   this is why.

Accounting tools
   ``sacct``.

.. rubric:: Sources

.. footbibliography::
