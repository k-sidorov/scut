==========================================
Running for someone else, and handing back
==========================================

A common arrangement: one person runs the campaign on their cluster, another
analyses it on theirs. scut keeps everything the analysis needs in the
campaign's numbered directory, so the hand-back is one archive.

The person running it
=====================

1. Get the config and the code it runs, at the commit to be measured. Declare
   that code as a ``[dependency.*]`` in the config (:doc:`dependencies`), so the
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
      sinfo -N -h -o '%N|%P|%l|%f' > sinfo.txt      # the node features, as seen now

5. Archive the numbered directory (not ``latest``, which is a symlink), with
   ``doctor.json``:

   .. code-block:: bash

      cd ..
      tar czf campaign.tgz --exclude='*.pkl' --exclude='*.pickle' \
          "$(readlink latest)" ../doctor.json

   It holds ``tasks.json`` (every command, factor, variable and dependency
   fingerprint), every run directory (stdout, stderr, events,
   ``outcome.json``, products), ``slurmlogs/``, ``nodes.tsv`` and
   ``sinfo.txt``. Pickle files are left out (submitit leaves some in
   ``slurmlogs/``): loading one runs code, so they do not belong in
   something sent to someone else, and the analysis does not read them.

   To hand over only some runs (one arm, one difficult instance, one
   suspicious task), ``scut view`` makes the same archive out of the box,
   pickle exclusion included: filter the table, then ``o`` and ``s`` for
   every task shown, or ``o`` and ``a`` for the highlighted one, with a
   progress bar (see :ref:`view-operations`). It writes the run directories
   and ``tasks.json``; ``slurmlogs/``, ``nodes.tsv``, ``sinfo.txt`` and
   ``doctor.json`` are added with ``tar`` as above.

6. Write down its checksum, and send that along by a different route (an
   email, a chat message), so the other side can tell that what arrived is
   what left:

   .. code-block:: bash

      sha256sum campaign.tgz

When the archive is too large to send
-------------------------------------

Thousands of runs add up: incompressible products, or a program that writes
a lot to stdout, can make the archive tens or hundreds of gigabytes. Check
first (``du -sh "$(readlink latest)"``), then pick from these, roughly in
this order.

**Send less.** Most of an archive is usually stdout, stderr and products,
and the analysis often needs much less than all of it:

- Send the small part first, so the analysis can start: ``tasks.json``,
  ``nodes.tsv``, ``sinfo.txt``, ``doctor.json``, and every run's
  ``outcome.json`` and ``events/``. Keep the rest on the cluster, and send
  it once someone knows they need it. Find out how long the cluster keeps
  it first: scratch is often cleared after a few weeks (see the cluster's
  page under :doc:`clusters/index`).
- Leave out what nobody will read: ``tar --exclude=stdout``, for example,
  drops every run's raw stdout, if its events have what the analysis uses. Say in the
  hand-over what was left out.
- Compress harder. ``xz -T0`` (or ``zstd -19 -T0``, where installed) often
  makes text-heavy run directories much smaller than ``gzip`` does. It
  does nothing for products that are compressed already.

**Split it.** Many services limit the size of one file, and a transfer of
one huge file that fails at 90 % starts again from zero. Pieces of a few
gigabytes can be sent, retried and checked one at a time:

.. code-block:: bash

   split -b 4G -d campaign.tgz campaign.tgz.part-
   sha256sum campaign.tgz campaign.tgz.part-* > SHA256SUMS
   # on the other side, once everything has arrived:
   sha256sum -c SHA256SUMS --ignore-missing && cat campaign.tgz.part-* > campaign.tgz
   sha256sum -c SHA256SUMS

**Move it without a laptop in between.** Copying a large archive down to a
laptop and up again doubles the transfer, over the slowest link.

- ``rsync -avP --partial`` from one cluster to the other, if either can
  reach the other over ssh. It resumes an interrupted transfer instead of
  restarting it. Many clusters only allow outgoing ssh from their login
  nodes or through a jump host; their documentation says which.
- `Globus <https://www.globus.org/>`__, if both sites run an endpoint
  (many research clusters do: check both clusters' documentation). It is
  made for exactly this: large transfers between institutions, retried and
  checked by the service, running while nobody is logged in.

**Use a file-sharing service of the institution.** When the clusters cannot
reach each other, a service either side's institution provides:

- At TU Delft, staff can share through OneDrive or SharePoint
  (Microsoft 365), and Dutch institutions also have SURF's services
  (SURF FileSender for one-off transfers, Research Drive for longer-lived
  shared folders). Look up the current size limits before you rely on one.
- The other institution will have its own equivalents; the person receiving
  can usually share a folder that the person sending uploads into, which
  avoids needing an account on the other side.
- Whatever the service, send the pieces and ``SHA256SUMS`` above, and check
  them on arrival.

Results that will back a publication are worth archiving properly once the
analysis is settled, in a research data repository such as 4TU.ResearchData
or Zenodo. That is a separate step from the hand-over, but the archive and
its checksum are what it needs.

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

Trying it before a real hand-back
=================================

`examples/pi-array <https://github.com/k-sidorov/scut/tree/master/examples/pi-array>`__
in scut's repository is a small campaign for exactly this: 32 tasks, each a
Monte Carlo estimate of pi from its own seed, run on the cluster and pooled on
another machine. Its ``analyze.py`` checks that the copied campaign's runs are
found where it now is, that every seed was collected once, and that the pooled
estimate is close to pi. Its README has the steps on both sides.
