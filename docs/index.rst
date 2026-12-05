====
scut
====

A tool for researchers whose CV shouldn't read "expert in sbatch flags."

scut turns one experiment config (``sweep.toml``: inputs, programs, factor
levels) into a campaign of thousands of short, single-CPU tasks, submits them
to Slurm as job arrays within your quota, captures a structured event stream
per run, and tells you afterwards which node, and which kind of CPU, each task
landed on.

.. code-block:: bash

   scut build sweep.toml -Dhere=$PWD    # -> experiments/1/tasks.json, and latest -> 1
   scut plan                            # what will run, without running it
   scut submit                          # into the queue, within quota
   scut status                          # how far along
   scut view                            # the same, full-screen
   scut nodes                           # which node ran what, and its CPU features
   scut collect --into corpus/          # the files the runs produced, uniquely named

Start with :doc:`install` and :doc:`config`; :doc:`campaign` then takes a
campaign from a smoke test to collected results. To be told when a campaign
finishes or fails without checking, set up :doc:`user/alerts`.

.. toctree::
   :maxdepth: 2
   :caption: Getting started

   install
   linux-only
   clusters/index

.. toctree::
   :maxdepth: 2
   :caption: Writing an experiment

   config
   variables
   dependencies
   parsers

.. toctree::
   :maxdepth: 2
   :caption: Running it

   campaign
   view
   local
   user/index
   postprocess
   chaining
   timing
   handoff
   troubleshooting

.. toctree::
   :maxdepth: 2
   :caption: Reference

   on-disk
   slurm
   cli
   agents
   design
   references
