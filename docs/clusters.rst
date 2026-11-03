=============
Cluster facts
=============

What scut depends on, for each cluster it has been used on: facts only.
How scut uses each of them is in :doc:`slurm`, so a new cluster needs only a
column here. Every cell names
its source: a documentation page (read on 2026-11-03), or someone who checked
on the machine. **Unconfirmed** marks what the documentation does not state,
or states inconsistently; ``scut doctor`` on the machine answers most of
those.

.. _DB policies: https://doc.dhpc.tudelft.nl/delftblue/DHPC-Policies/
.. _DB python: https://doc.dhpc.tudelft.nl/delftblue/Python/
.. _DB slurm: https://doc.dhpc.tudelft.nl/delftblue/Slurm-scheduler/
.. _DB accounts: https://doc.dhpc.tudelft.nl/delftblue/Accounting-and-shares/
.. _DB root: https://doc.dhpc.tudelft.nl/delftblue/
.. _M3 resources: https://docs.erc.monash.edu/Compute/HPC/M3/RunningJobsOnM3/SpecifyingResources/
.. _M3 partitions: https://docs.erc.monash.edu/Compute/HPC/M3/RunningJobsOnM3/PartitionsAndQOS/
.. _M3 mon_qos: https://docs.erc.monash.edu/Compute/HPC/M3/Software/HelpfulCommands/mon_qos/
.. _M3 quotas: https://docs.erc.monash.edu/Compute/HPC/M3/Files/StorageQuotas/
.. _M3 dirs: https://docs.erc.monash.edu/Compute/HPC/M3/Files/KeyDirectories/
.. _M3 python: https://docs.erc.monash.edu/Compute/HPC/M3/Software/Python/
.. _M3 batch: https://docs.erc.monash.edu/Compute/HPC/M3/RunningJobsOnM3/BatchJobs/
.. _M3 how: https://docs.erc.monash.edu/Compute/HPC/M3/GettingStarted/HowM3Works/
.. _M3 overquota: https://docs.erc.monash.edu/Compute/HPC/M3/Files/RunOverQuota/

.. list-table::
   :header-rows: 1
   :widths: 18 41 41

   * - Fact
     - DelftBlue
     - Monash M3
   * - CPU partitions
     - ``compute-p1`` (48 CPUs/node), ``compute-p2`` (64 CPUs/node); the old
       name ``compute`` is being removed (`DB slurm`_)
     - ``comp``, the default: 79 nodes, up to 96 CPUs/node (`M3 partitions`_);
       also ``m3i``, ``m3j``, ``m3m``, ``short``, ...
   * - CPU types within a partition
     - one kind per partition (phase 1 / phase 2 nodes) (`DB slurm`_)
     - **Unconfirmed.** M3 has both: a sample lists a ``comp`` node with
       ``amd,EPYC9534,r9`` and a ``peach`` node with
       ``cascadelake,r9,Xeon-Gold-5220R,intel`` (`M3 resources`_). The docs do
       not show ``comp`` itself mixing vendors: run ``scut doctor``
   * - Selecting a CPU type
     - not needed
     - ``--constraint``, e.g. ``intel``; Intel-built binaries can fail on
       AMD with "illegal instruction" (`M3 resources`_). In scut:
       ``[slurm] constraint``
   * - Hyper-threading
     - (not stated)
     - off on all nodes (`M3 resources`_)
   * - Maximum wall time
     - 120 h for research accounts, 24 h for education and innovation
       (`DB slurm`_, `DB accounts`_)
     - 7 days in a sample ``normal`` QOS (`M3 mon_qos`_); **unconfirmed** as
       current
   * - ``--account``
     - optional: without it, jobs go to ``innovation``, the default for every
       NetID. Research accounts (``research-<faculty>-<department>``) are
       requested through the Self Service Portal (TOPdesk) (`DB accounts`_).
       Set ``[slurm] account``: see the limits below
     - **Unconfirmed.** The account is the project (e.g. ``nq46``)
       (`M3 mon_qos`_); the sample batch script names none (`M3 batch`_).
       scut does not need one: without ``[slurm] account`` the default is
       charged, and ``scut doctor`` shows which it is
   * - QOS
     - Jobs run under ``normal`` (``MaxSubmitPU`` 10000, flag
       ``DenyOnLimit``): no account has a default QOS, and jobs without
       ``--qos`` ran under ``normal`` (``sacctmgr``, ``sacct``, Konstantin,
       2026-11-03). Also allowed: ``reservation``, which has
       ``RequiresReservation`` and so works only inside a reservation DHPC
       creates; scut never picks it
     - about six per user; "You should never need to ask for a specific QoS"
       (`M3 mon_qos`_). scut reads the quota from your default QOS
   * - Account limits
     - Live, ``sacctmgr list user $USER withassoc`` (Konstantin, 2026-11-03):
       ``research-eemcs-st`` MaxJobs 64, **MaxSubmit 1000**, MaxWall 5 days;
       ``innovation`` **MaxJobs 1**, MaxSubmit 10, MaxWall 1 day. The docs say
       innovation runs "no more than 4 jobs running simultaneously" (`DB
       accounts`_): the live limit is stricter. Education: 8 running, 100
       queued (`DB accounts`_). Which of these apply follows Slurm's
       hierarchy (:doc:`slurm`): QOS ``normal``'s 10000 submitted overrides
       the association's MaxSubmit, so the submit quota is 10000 on both
       accounts; running jobs and wall time come from the association.
       ``scut doctor`` shows yours, with the level each came from
     - sample ``normal`` QOS: ``MaxJobsPU`` 1000, ``MaxTRESPU`` cpu=250
       (`M3 mon_qos`_); ``MaxSubmitPU`` **unconfirmed**
   * - ``MaxArraySize``
     - (not stated): run ``scut doctor``; scut caps its arrays at it
     - (not stated): run ``scut doctor``; scut caps its arrays at it
   * - System ``python3``
     - 3.6.8, too old for the wrapper; ``module load 2026 cpu python`` gives
       3.13 (`DB python`_)
     - ``/usr/bin/python3``, version not stated (`M3 python`_); a 3.7.3 sample
       is old output (`M3 mon_qos`_). **Unconfirmed**
   * - Home
     - 30 GB, backed up, shared with compute nodes (`DB policies`_)
     - 15 GB soft / 20 GB hard, not backed up (`M3 quotas`_)
   * - Project storage
     - for a limited time, on request (`DB root`_)
     - ``/projects/<id>``, 500 GB, backed up (`M3 quotas`_, `M3 dirs`_)
   * - Scratch
     - ``/scratch``, at most 5 TB, cleared regularly, shared with compute
       nodes (`DB policies`_)
     - ``/scratch2/<id>``, 3 TB, not backed up; ``/scratch`` was retired in
       April 2025 (`M3 quotas`_, `M3 dirs`_)
   * - Per-job local disk
     - (not stated)
     - ``/tmp`` in a job is a larger local filesystem, deleted when the job
       ends (`M3 dirs`_). The docs name both variables for redirecting temp
       files: ``TEMPDIR`` (`M3 dirs`_) and ``TMPDIR``, whose example uses the
       retired ``/scratch`` (`M3 overquota`_). **Unconfirmed** which one jobs
       get
   * - Login nodes
     - "only for setting up and starting your jobs" (`DB root`_)
     - "We will kill any heavyweight processes that we find on the login node
       and notify you when this happens" (`M3 how`_)
   * - Partition QOS
     - none on ``compute-p2`` (``QoS=N/A``; Konstantin, 2026-11-03)
     - **unconfirmed**: run ``scut doctor``
   * - QOS flags
     - every QOS has ``DenyOnLimit``: a job over a QOS limit is rejected at
       submission, not left pending (``sacctmgr``; Konstantin, 2026-11-03)
     - **unconfirmed**
   * - sbatch requirements
     - ``--ntasks`` must be given (measured, issue #10, 2026-10-27); scut
       always passes ``--ntasks=1``
     - (not stated)
   * - Slurm mail
     - ``--mail-user`` is rejected: "Mail is always sent to the mailbox
       coupled to your TU Delft NetID account". An array sends one "Slurm
       Array Summary" mail, under the job name given at submission (renaming
       a running job does not change it). ``MailProg`` is ``/bin/mail``, and a
       compute node can send mail with it, from your own address (measured,
       issue #10, 2026-10-27)
     - (not checked)
   * - Compute-node network
     - none (measured, issue #10, 2026-10-27)
     - **unconfirmed**
   * - Accounting tools
     - ``sacct``
     - ``sacct``, ``jobstats``, ``show_cluster``, ``mon_qos``, ``smux``
       (`M3 mon_qos`_)

To see your own account limits, as the DelftBlue docs give it (`DB
accounts`_), or with ``scut doctor``, which shows the same per account:

.. code-block:: bash

   sacctmgr list user $USER withassoc format='user%-20,account%-45,maxjobs,maxsubmit,maxwall,maxtresperjob%-40'

When someone confirms a cell on the machine, replace "unconfirmed" with
"confirmed by <name> on <date>" and, where it changed scut's behaviour, add
their ``scut doctor --json`` output as a test fixture (``tests/fixtures/qos``).
