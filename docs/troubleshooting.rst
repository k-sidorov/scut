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
   Your queued and running jobs already fill ``MaxSubmitPU``. Run ``scut
   submit`` again once some finish.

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

      Jobs run on ``innovation`` and are limited to 10 in the queue
         No ``account`` reached sbatch, so the default ``innovation`` account
         was used. Set ``[slurm] account = "research-<faculty>-<department>"``.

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
