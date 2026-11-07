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
   Not stated. ``scut doctor`` shows it, and scut caps its arrays at it.

Software
========

System ``python3``
   3.6.8, too old for the wrapper. ``module load 2026 cpu python`` gives
   3.13 (`DB python`_); :doc:`../install` has the steps.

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

Accounting tools
   ``sacct``.
