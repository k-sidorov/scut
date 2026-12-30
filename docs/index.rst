====
scut
====

A tool for researchers whose CV shouldn't read "expert in sbatch flags."

scut turns one experiment config (``sweep.toml``: inputs, programs, factor
levels) into a campaign of thousands of short, single-node tasks (one CPU each unless you ask
for more, or for a GPU: :doc:`gpu`), submits them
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
   gpu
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

Citing
======

If you use scut in published work, please cite the software until a paper
about it is published. The recommended citation is its archived record on
4TU.ResearchData, `doi:10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60
<https://doi.org/10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60>`__, which
always resolves to the latest version. To cite the exact version you used, take
its DOI from the record page (``scut --version`` shows which release you have):
``0.8.0rc1`` is `doi:10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60.v1
<https://doi.org/10.4121/0bf0694b-3e80-4718-814b-e2d8606d0d60.v1>`__.
