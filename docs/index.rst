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
   scut nodes                           # which node ran what, and its CPU features
   scut collect --into corpus/          # the files the runs produced, uniquely named

The README covers the config format, parsers and what ends up on disk. This
site covers running scut on a particular cluster, and why it is built the way
it is.

.. toctree::
   :maxdepth: 2
   :caption: Running it

   install
   linux-only
   clusters/index
   variables
   campaign
   timing
   handoff
   troubleshooting

.. toctree::
   :maxdepth: 2
   :caption: Reference

   slurm
   cli
   agents
   design
