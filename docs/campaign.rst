======================
A campaign, end to end
======================

The order below is the one to follow on any cluster. Each step reads what the
previous one wrote; none of them leaves anything running on the login node.

0. Check the machine
====================

.. code-block:: bash

   scut doctor

Read every ``warn`` and ``unknown`` line before going on. The usual ones: the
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
