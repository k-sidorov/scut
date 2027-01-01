===============
Troubleshooting
===============

Start with ``scut doctor``: most problems below show there, under "Needs a
look" (``warn``) or "Could not find out" (``unknown``), which come first. What
it suggests doing is gathered at the top, under "To do"; ``scut doctor --todo``
prints only that list. Every refusal also prints what to do instead (``->``);
with ``--json`` it is the ``remedy`` field.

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
   from; :doc:`slurm`). Run ``scut submit`` again once some finish.

"account ... runs 1 task at a time" (a warning at submit), or "running at once" in ``scut doctor``
   The account's association limits will make a large campaign slow. It
   still runs. The fix is per campaign: set ``[slurm] account`` in its
   ``sweep.toml`` to an account that runs more at once. ``scut doctor`` names
   one if you have it, and otherwise says to request a project or research
   account. When the slow account is your default (``innovation`` on
   DelftBlue), the doctor keeps warning even if every campaign names a better
   one, since scut has no per-user account setting yet (`#70
   <https://github.com/k-sidorov/scut/issues/70>`__); the machine itself is fine.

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

Alert "wrapper never started", or ``Illegal instruction`` in a task's log
   The node could not run the Python the campaign was built with. On a mixed
   cluster it may be built for another CPU (DelftBlue's 2025 modules on the
   V100 nodes, :doc:`clusters/delftblue`). Load a Python that runs there,
   build again, and submit the new campaign.

A GPU campaign's ``scut submit`` is refused over ``[postprocess]``
   The end-of-campaign job would hold a GPU node without using it. Name a CPU
   partition there (:doc:`gpu`).

A campaign is "halted"
   A declared dependency or the wrapper changed under a running campaign. See
   ``scut alerts`` and ``scut agent-help halts``.

My program needs time to clean up before it is cut off
   It gets ``SIGTERM`` at the time limit, then a grace period before
   ``SIGKILL`` (``KillWait`` on Slurm, 30 s locally). Do the cleanup on
   ``SIGTERM``; :doc:`slurm` has an example script. For anything you measure,
   give the program its own time budget below ``time_limit_minutes``.

``scut nodes``: "N task(s) had no sacct row"
   Still pending, or past the cluster's accounting retention. Run ``scut
   nodes`` soon after a campaign finishes.

Node features are empty in ``nodes.tsv``
   ``sinfo`` failed (see the warning), the site does not label nodes, or the
   report was made from ``--sacct-file`` without ``--sinfo-file``.

I pressed Ctrl-C during ``scut submit``, or the ssh session dropped
   Nothing is lost or submitted twice. Once sbatch has accepted an array,
   scut holds Ctrl-C, a hang-up and SIGTERM until ``tasks.json`` records it,
   then stops. Run ``scut submit`` again for the rest.

``scut submit`` stops: "sbatch accepted array ..., but ... could not be written"
   The array is queued, but ``tasks.json`` could not be updated (home over its
   quota, a filesystem error). If the message says the job ids are kept in
   ``unrecorded/``, free space and run ``scut submit`` again: it records them
   first and does not submit those tasks a second time. If it says neither
   file could be written, do not run ``scut submit`` on the campaign until you
   have freed space and cancelled the array it names (``scancel``).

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
         account`` (your project, e.g. ``nq46``) and, if needed, ``qos``:
         FIT's ``fitc`` partition needs ``qos = "fitcq"`` (:doc:`clusters/m3`).

      Results differ between inputs more than expected
         Check the ``features`` column of ``nodes.tsv``: the inputs may have
         run on different CPU types.
