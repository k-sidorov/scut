===============
Troubleshooting
===============

Start with ``scut doctor``: most problems below show there as a ``warn`` or
``unknown`` line. Every refusal also prints what to do instead (``->``); with
``--json`` it is the ``remedy`` field.

Anywhere
========

``scut build`` refuses: "python3 is Python 3.x, which the wrapper cannot run under"
   The first ``python3`` on ``PATH`` is older than 3.9. Load a newer one
   (:doc:`install`) and build again; the new campaign records it.

"refused here, a Slurm login node" (``submit --local``, ``scut run``)
   Local runs are not allowed on a login node. Smoke-test by building over a
   tiny glob and ``scut submit`` (:doc:`campaign`).

``scut submit`` submits nothing: "no quota headroom"
   Your queued and running jobs already fill the quota: the submit limit
   that applies to your jobs (``scut doctor`` shows it and where it comes
   from; `Slurm's limit hierarchy <https://slurm.schedmd.com/resource_limits.html>`__). Run ``scut submit`` again once some finish.

"account ... runs 1 task at a time" (a warning at submit, or in ``scut doctor``)
   The account's association limits will make a large campaign slow. It
   still runs; request a project or research account and set ``[slurm]
   account`` to it.

"account ... allows jobs of at most ..."
   ``time_limit_minutes`` is longer than the wall limit that applies: with
   ``DenyOnLimit`` sbatch rejects the jobs, otherwise they never start.
   Lower it, or use an account that allows it.

"QOS ... requires a reservation"
   ``[slurm] qos`` names a QOS with ``RequiresReservation``; scut passes no
   ``--reservation``, so sbatch rejects the jobs. Remove the ``qos`` line.

"submit quota ... (fallback)" or "the first QOS that sets one" in ``scut doctor``
   scut could not tell which QOS your jobs run under. Name it in
   ``[slurm] qos`` and rebuild, so both sbatch and the quota use it.

A campaign is "halted"
   A declared dependency or the wrapper changed under a running campaign. See
   ``scut alerts`` and "Halted campaigns" in ``scut agent-help``.

``scut nodes``: "N task(s) had no sacct row"
   Still pending, or past the cluster's accounting retention. Run ``scut
   nodes`` soon after a campaign finishes.

Node features are empty in ``nodes.tsv``
   ``sinfo`` failed (see the warning), the site does not label nodes, or the
   report was made from ``--sacct-file`` without ``--sinfo-file``.

.. tab-set::
   :sync-group: cluster

   .. tab-item:: DelftBlue
      :sync: delftblue

      sbatch rejects the job: ``--ntasks``
         DelftBlue's sbatch requires ``--ntasks``; scut always passes
         ``ntasks=1``. If you see this, the job did not come from ``scut
         submit``.

      ``--mail-user`` is rejected
         Mail always goes to your NetID's mailbox; scut never passes it.

      One task runs at a time, ten at most are queued
         The job ran on ``innovation`` (MaxJobs 1, MaxSubmit 10, 1 day), the
         default account. Set ``[slurm] account =
         "research-<faculty>-<department>"``; researchers request one through
         the Self Service Portal.

      Can I use the ``reservation`` QOS?
         Only inside a reservation DHPC has created for you: it has
         ``RequiresReservation``, and scut passes no ``--reservation``.

      The queue is slow for hours
         Normal at busy times. ``scut submit`` again later; nothing is lost.

   .. tab-item:: Monash M3
      :sync: m3

      "Illegal instruction" in a run's ``stderr``
         The binary was built for another CPU than the node's (for example
         Intel-optimised code on an AMD node). Build on the target CPU type,
         or pin one with ``[slurm] constraint`` (:doc:`timing`).

      Writes to home fail
         Over the 15 GB soft limit for more than a week. Move uv's directories
         to ``/projects`` (:doc:`install`) and clean ``~/.cache``.

      sbatch rejects the job for its account or QOS
         Check ``scut doctor``'s associations table and set ``[slurm]
         account`` (your project, e.g. ``nq46``) and, if needed, ``qos``.

      Results differ between inputs more than expected
         Check the ``features`` column of ``nodes.tsv``: the inputs may have
         run on different CPU types.
