===============
Running locally
===============

On a machine without Slurm (your own Linux machine, or WSL2: see
:doc:`linux-only`), ``scut submit --local`` runs the tasks right here, with no
scheduler. On a Slurm login node it is refused: a shared login node is no place
for them, and a smoke test belongs in the queue (:doc:`campaign`).

Your first local campaign
=========================

After :doc:`install`, try two small runs on a Linux machine without Slurm.
This example needs only the system ``python3`` that ``scut doctor`` checks.
Create a new directory and save the following as ``sweep.toml`` there:

.. code-block:: toml

   experiment_root = "${here}/experiments"

   [input.example]
   arguments = ["config", "path|${here}/*.toml"]

   [factors]
   seed = [1, 2]

   [program.example]
   command = ["python3", "-c", "import sys; print('seed:', sys.argv[1])", "${seed}"]

**Why the example has an input.** scut builds every task from an *input* (the
thing an experiment is run on: an instance file, a dataset) crossed with the
*factors* (the settings you compare). An ``[input.*]`` table is required, because
the tasks of one input are kept together (see :doc:`design`). This program has
nothing to run on, so its input is a stand-in. The glob ``${here}/*.toml`` matches
one file that is certain to exist, ``sweep.toml`` itself, so there is exactly one
input and the two seed values give two tasks. The program ignores it: the command
mentions no ``${input}``, so scut appends the input's kind and path to the
arguments, and ``python3 -c`` simply does not read them. Use a directory with no
other TOML files, or the glob matches those too and you get more tasks. In a real
experiment the glob names your instance files (:doc:`config`).

There is no ``[slurm]`` or ``[resource_limits]``: a campaign that only runs
locally needs neither. To submit it to Slurm later, add them and build again
(:doc:`config`).

From that directory, run:

.. code-block:: bash

   scut doctor
   scut build sweep.toml -Dhere="$PWD"
   scut plan
   scut submit --local --jobs 1
   scut status

Check that ``plan`` reports two tasks and shows the command you expect before
submitting. After both have finished, ``status`` reports two done. Each run's
output and outcome are under ``experiments/latest/experiments/``; see
:doc:`on-disk` for the layout. A new ``build`` creates a new numbered campaign.
For a real experiment, replace the input and command and read :doc:`config`.

The same steps, recorded: writing ``sweep.toml``, then the five commands.

.. raw:: html

   <video controls muted playsinline preload="metadata" style="width: 100%"
          aria-label="Writing sweep.toml, then building, planning and running two tasks locally">
     <source src="_static/first-campaign.mp4" type="video/mp4">
   </video>

Checking local capacity
=======================

Before choosing ``--jobs``, run ``scut doctor --json``. It reports physical cores
within this process's CPU affinity alongside logical CPUs and current host memory,
swap, load, and CPU pressure. Load and pressure are snapshots, not predictions of
how busy the host will be when a scheduled run starts. CPU pressure measures time
tasks have to wait for CPU :footcite:p:`kernel-psi`.

For unattended runs, look for a reachable systemd user manager and enabled
lingering. With lingering off, ``--todo`` explains how to keep timers running
after logout; the doctor changes no settings. On cgroup v2 it also reports the
user manager's available controllers and the user slice's local CPU and memory
ceilings. A parent cgroup may impose a tighter limit :footcite:p:`kernel-cgroup-v2`.
Facilities the machine does not expose are reported as unknown.

Now
===

.. code-block:: bash

   scut submit --local --jobs 4                  # 4 tasks at a time, until all are done
   scut submit --local --jobs 4 --until 07:30    # stop by then; the rest stays pending
   scut submit --local --limit 10                # only the first 10 pending tasks

- ``--jobs`` **is how many tasks run at once** (default 1). A ``--jobs`` above the
  physical cores this run may use gets a warning: two tasks on the two hyperthreads of one
  core slow each other down, so each runs slower and its time is noisier. That is fine
  when runtimes do not matter (generating instances, say); when they are part of the
  result, stay at or below the number of cores the warning names.
- For preprocessing or other work whose runtime you will not measure, use
  ``--nice 10`` to let other work take the CPU first. Choose 1 to 19 (higher
  means lower priority); if the runner is already below that priority, scut
  keeps it there. Each task's wrapper and its children inherit the setting. It
  works with ``--at`` as well: ``schedule list`` shows the request and the run's
  JSON summary and ``tasks.json`` record the effective niceness. Omit the flag
  for timing comparisons; schedule those for when the machine will be idle.
- The order is the campaign's: an input's arms run next to each other, as on Slurm
  (:ref:`invariant 1 <invariants>`).
- Ctrl-C stops the run the same way a deadline does (below): nothing is lost, and the
  next ``scut submit --local`` picks up what is left.

With a ``[postprocess]`` hook, the run that leaves nothing pending also runs it, at the end
and under the same lock (:doc:`postprocess`). A run stopped by ``--until``, Ctrl-C or ``--limit``
does not: the campaign is not finished yet.

Later
=====

For a box that sits idle overnight. The run happens here, at a fixed time, as a systemd
user timer:

.. code-block:: bash

   scut submit --local --at 22:00 --until 07:30 --jobs 8   # prints the resolved times
   scut schedule list                                      # scheduled / running / done / ...
   scut schedule cancel <id>                               # refuses a running one without --stop

``WHEN`` is ``+90m``-style, ``HH:MM`` (the *next* one, possibly tomorrow), or ISO-8601. When
scheduling, a relative ``--until`` counts from ``--at``. ``--dry-run`` shows the unit files
and changes nothing.

- ``--wake`` wakes the machine from suspend for the run (systemd's ``WakeSystem``).
- **A missed run is skipped, not run late.** If the machine was off or asleep and the
  run cannot start within ``--grace`` (15 min) of its time, it is recorded as ``missed``.
  ``--catch-up`` makes it run however late.
- **A deadline or a cancellation does not cost results.** At the ``--until`` deadline,
  running tasks get SIGTERM, which the wrapper forwards, and go back to ``pending`` marked ``interrupted``.
  Tasks that were never started stay ``pending``. Rerunning picks both up.
- **A stop reaches everything a task started.** Each local task runs in its own process
  group, and SIGTERM (then SIGKILL, 30 s later) goes to the whole group, so a program's
  own children (a solver, a shell script's commands) do not keep running after the
  deadline. A program that wants to wind its children down itself still gets the
  SIGTERM first-hand.
- **Lingering must be on** (``sudo loginctl enable-linger $USER``, once). Without it, user
  timers die at logout, so a run scheduled before walking away would never fire. scut
  refuses to schedule until then; ``--no-linger-check`` overrides that for a session that
  stays logged in.
- One run at a time per tasks.json: a second run finds it locked and does nothing (``locked``).
- Each run leaves ``schedules/<id>.log`` and ``schedules/<id>.json`` (its outcome) next to
  ``tasks.json``.

How a scheduled run went is also an alert: ``schedule.done``, ``failed``, ``interrupted``,
``halted``, ``missed`` or ``lost`` (:doc:`user/alerts`).

Why systemd rather than cron:

- **The job is one-shot.** cron only does recurring jobs, and ``at`` is often not installed.
- **Each schedule is its own pair of files**, not a line in a shared crontab.
- **systemd can be asked what happened.** That is what lets ``schedule list``, or an
  agent, tell ``scheduled``, ``running``, ``done``, ``failed`` and ``missed`` apart.

.. footbibliography::
