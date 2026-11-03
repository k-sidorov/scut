==========================================
Running for someone else, and handing back
==========================================

A common arrangement: one person runs the campaign on their cluster, another
analyses it on theirs. scut keeps everything the analysis needs in the
campaign's numbered directory, so the hand-back is one archive.

The person running it
=====================

1. Get the config and the code it runs, at the commit to be measured. Declare
   that code as a ``[dependency.*]`` in the config (see the README), so the
   campaign records exactly which build ran.

2. Install scut and check the machine (:doc:`install`):

   .. code-block:: bash

      scut doctor --json > doctor.json

3. Build, smoke-test, submit and follow it as in :doc:`campaign`.

4. When ``scut status`` shows nothing ``pending`` or ``submitted``, record the
   nodes while the cluster still has them in accounting, and keep the raw
   Slurm answers next to the report:

   .. code-block:: bash

      cd experiments/latest
      scut nodes                                    # -> nodes.tsv, with CPU features
      sinfo -N -h -o '%N|%f' > sinfo.txt            # the node features, as seen now

5. Archive the numbered directory (not ``latest``, which is a symlink), with
   ``doctor.json``:

   .. code-block:: bash

      cd ..
      tar czf campaign.tgz "$(readlink latest)" ../doctor.json

   It holds ``tasks.json`` (every command, factor, variable and dependency
   fingerprint), every run directory (stdout, stderr, events,
   ``outcome.json``, products), ``slurmlogs/``, ``nodes.tsv`` and
   ``sinfo.txt``.

The person analysing it
=======================

Unpack it anywhere. The reading commands find the run directories under
wherever ``tasks.json`` now is, and work on a machine without Slurm:

.. code-block:: bash

   tar xzf campaign.tgz
   scut status 3/tasks.json
   scut collect 3/tasks.json --into corpus/
   scut plan 3/tasks.json          # scut version, wrapper, dependency fingerprints

``nodes.tsv`` is already there. To redo it from a saved ``sacct`` output, pass
both saved files; scut never asks this machine's ``sinfo`` about another
cluster's nodes:

.. code-block:: bash

   scut nodes 3/tasks.json --sacct-file sacct.txt --sinfo-file 3/sinfo.txt

**Did both clusters run the same thing?** ``scut plan`` on each campaign
prints its dependency fingerprints (git commit and tree state, file hashes).
The same fingerprints mean the same binaries and inputs ran on both clusters,
and the ``features`` columns of the two ``nodes.tsv`` say on what hardware.

Campaigns built with a scut older than the ``campaign_dir`` field are not
re-rooted: ``status`` and ``collect`` look for runs at the paths of the
machine that built them.
