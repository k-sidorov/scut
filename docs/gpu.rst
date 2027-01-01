=========
GPU tasks
=========

A campaign whose tasks each use one GPU is written like any other, with two more lines:

.. code-block:: toml

   [resource_limits]
   time_limit_minutes = 30
   cpus = 2
   mem_per_cpu = 4000
   gpus = 1                  # per task: sbatch --gpus-per-task

   [postprocess]
   partition = "compute-p2"  # where the job at the end goes: not a GPU node

``scut doctor`` shows how many GPUs each partition has, where Slurm says (its
``Partitions`` table).

Each task is still one job array element with its own allocation. scut does not run
several tasks on one GPU.

What differs from a CPU campaign
================================

- **At most 8 tasks run at once**, unless ``[slurm] max_running`` says otherwise. GPUs
  are few, and a site may not cap them per user: on DelftBlue one research account could
  hold a whole partition. The cap is ``--array``'s ``%N``
  :footcite:p:`slurm-sbatch`, which holds within one array, so each array also waits for
  the one before it.
- **The job at the end needs a partition** (:doc:`postprocess`), so that it does not sit
  on a GPU node without using the GPU.
- **A local run takes one task at a time** (``--jobs 1``): scut assigns no devices.
- **Each run records its GPU.** ``outcome.json`` has ``gpus``, a list of ``name`` and
  ``uuid`` as ``nvidia-smi`` shows them to the run, and ``scut nodes`` adds the columns
  ``gpu`` and ``gpu_uuid`` to ``nodes.tsv``. Where Slurm confines a job to its devices,
  as DelftBlue does, these are the run's own; on a machine that does not, a local one
  included, they are every GPU there. A MIG slice is listed as its whole card.
- **Timings are comparable within one GPU model.** Keep a campaign on one partition that
  has one kind of card.

Before submitting thousands
===========================

- **Make the environment on the login node.** Compute nodes have no network, so
  download packages, data and weights first.
- **Run one task** (``scut submit --limit 1``) and check that it used the GPU well. A GPU
  is billed far above a CPU core, and an idle one gets noticed.
- **Check the wrapper's Python.** It is recorded at ``scut build`` and must run on the GPU
  nodes too (``scut plan`` prints it on its ``wrapper`` line). One that does not fails
  every task, with a ``wrapper.unstarted`` alert. See :doc:`clusters/delftblue`.
- **Keep heavy reading off shared storage.** Copy a dataset of many small files to the
  node's ``/tmp`` in the task.

An example
==========

`examples/nbody-gpu <https://github.com/k-sidorov/scut/tree/master/examples/nbody-gpu>`__
in scut's repository asks how many stars a collapsing cluster throws out: 32 tasks, each a
gravitational n-body simulation with its own starting state, which a GPU runs many times
faster than one CPU core. Its README has the steps on a cluster and on your own GPU.

.. rubric:: Sources

.. footbibliography::
