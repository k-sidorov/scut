======================
A campaign, end to end
======================

The order below is the one to follow on any cluster. Each step reads what the
previous one wrote; none of them leaves anything running on the login node.

0. Check the machine
====================

.. code-block:: bash

   scut doctor

Read every ``warn`` and ``unknown`` finding before going on; where there is
something to do about one, its "To do:" line says what. The usual ones: the
wrapper's python3 is below 3.9 (load a module, :doc:`install`), or the quota
was guessed from the first QOS (name yours with ``[slurm] qos``).

1. Smoke test on a tiny glob
============================

Login nodes refuse local runs, so a smoke test is a small campaign submitted
to the queue. Narrow the input glob to a handful of files with ``-D``:

.. code-block:: bash

   scut build sweep.toml -Ddata=$PWD/data-tiny ...   # a directory with 2-3 inputs
   scut plan                                         # read the first task's exact argv
   scut submit
   scut status                                       # later; not in a loop
   ls experiments/latest/experiments/                # one dir per run: stdout, stderr, events

Check one run's ``stderr`` and ``outcome.json`` before going further.

2. Build the real campaign
==========================

.. code-block:: bash

   scut build sweep.toml -Ddata=... ...     # a new numbered dir; latest -> it
   scut plan                                # task count, blocks, the first argv

``plan`` says how many tasks there are and how many arms each input has. The
rightmost factor varies fastest, so the arms being compared are adjacent and
are submitted together.

3. Submit, as often as it takes
===============================

.. code-block:: bash

   scut submit

It submits as much as the quota allows, in whole per-input blocks, and
records every batch. Run it again later (tomorrow, after the first arrays
finish) for the rest; it never submits a task twice.

4. Follow it
============

.. code-block:: bash

   scut status            # counts by status; --json for scripts
   scut alerts            # a finished or halted campaign shows here

Check when you want to know, not on a timer: a ``watch scut status`` on a
login node is exactly the kind of process that gets noticed.

``scut status`` counts what ``tasks.json`` records, and below it what is happening *now*: a task
that is ``submitted`` there is ``queued`` (with Slurm's reason), ``running`` (with its node), or
``missing``, killed by Slurm before its wrapper could write an outcome. ``sacct`` says why:
``timeout``, ``oom``, ``node_fail``, ``cancelled``, or ``unknown`` once accounting has forgotten it.
Under the counts, each arm's progress: arms that drift apart (more than 10 points of
completion) are the confound the task order exists to prevent, so they are flagged. And the
backlog: how many tasks are not submitted yet, and how much of the quota is free for the
next ``scut submit``.

``scut status --watch`` redraws that every minute (``--interval``, at least 30 s), until Ctrl-C.
It asks ``squeue`` once per refresh and ``sacct`` only about tasks that have newly gone
missing; ``--no-slurm`` asks neither. For every task in a table, see :doc:`view`.

5. Which nodes ran what
=======================

.. code-block:: bash

   scut nodes             # -> experiments/latest/nodes.tsv

``nodes.tsv`` has one row per task: node, Slurm state, elapsed time, and the
node's features (CPU type, where the site labels it). The log says how many
inputs ran all their arms on one node, and warns if the campaign ran on more
than one kind of CPU (:doc:`timing`).

6. Collect what the runs produced
=================================

.. code-block:: bash

   scut collect --into corpus/

Each run's declared product is linked into ``corpus/``, named after its
input, without copying. ``collect`` is safe while the campaign still runs,
and running it again only adds what is new.
