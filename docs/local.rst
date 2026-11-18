===============
Running locally
===============

On a machine without Slurm (your own Linux machine, or WSL2: see
:doc:`linux-only`), ``scut submit --local`` runs the tasks right here, with no
scheduler. On a Slurm login node it is refused: a shared login node is no place
for them, and a smoke test belongs in the queue (:doc:`campaign`).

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
- The order is the campaign's: an input's arms run next to each other, as on Slurm
  (:ref:`invariant 1 <invariants>`).
- Ctrl-C stops the run the same way a deadline does (below): nothing is lost, and the
  next ``scut submit --local`` picks up what is left.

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
