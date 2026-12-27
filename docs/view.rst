Viewing a campaign
==================

``scut view`` is ``scut status --watch`` full-screen, with every task in a table. It
needs Textual, which is an optional extra, so ``scut --help`` and every other command stay
fast without it:

.. code-block:: bash

   uv tool install "scut-cli[tui]"   # the viewer needs Textual
   scut view                    # experiments/latest/tasks.json

The recording below is a campaign of 13,020 tasks on DelftBlue: progress per arm, two
filters on the task table, one of the failed or killed tasks they leave shown, opened in
full, then an archive of all of those. Loading is cut out, and the archive's progress bar
is sped up.

.. raw:: html

   <video controls muted loop playsinline preload="metadata" style="width: 100%"
          aria-label="scut view: progress per arm, filtering tasks, archiving them">
     <source src="_static/view.mp4" type="video/mp4">
   </video>

What it shows
-------------

- Before anything has run it shows the plan: every task, and the full command line of the
  one under the cursor. ``/`` filters (``arm=run/seed=1``, ``seed=1``, ``set=hard``,
  ``state=failed|killed``, or words of the task id), so checking one task per arm takes a
  few keys. See :ref:`view-filter`.
- A task is named by one column per part of its id: ``program``, one column for each
  factor of the config (its name in the header, its level in the cell), ``set`` (the
  input set) and ``run`` (the run name). These come first, the same before and during a
  run; what only one has follows them (``#`` in the plan, ``state``, ``node``, ``elapsed``
  and the reason in a run). With many factors they can be wider than the terminal, and the
  table then scrolls sideways.
- Once it runs: state, node, run time and Slurm's reason per task; ``f`` cycles through
  failed, missing, running, queued, and so on. Enter shows one task in full: where it ran,
  its factor levels, its command, its ``outcome.json``, the end of its stdout and stderr,
  and its last events. There, ``c`` copies the command (to rerun the task by hand) and
  ``l`` opens its logs in ``$PAGER``.
- ``o`` opens the operations on the highlighted task: copy its run directory's path or its
  command, read one of its logs, or archive it; ``z`` archives every task the table shows.
  See :ref:`view-operations`.
- Tabs (``t``): which node ran how many tasks of each arm, and the campaign's local
  schedules.
- ``s`` runs ``scut submit`` (or, on your own machine, a local run that carries on after
  you quit), and ``c`` runs ``scut collect``, each after showing you the command.
- ``A`` (capital) runs ``scut abort``, on a Slurm machine, and is the one key that cannot be
  taken back; see below.

.. _view-filter:

Filtering
---------

A filter is a list of words and ``key=pattern`` terms, and a task is shown if it matches all
of them, and the state tab. A word must be part of the task id. A pattern is a shell glob
(``*``, ``?``, ``[...]``) for the whole value.

The keys follow the columns: ``program``, each factor by its name, ``set``, ``run``,
``state`` and ``node``. ``arm`` is the program and levels together
(``arm=solve/seed=1``), and ``input`` the set and run name (``input=hard/i00*``). If a
factor is called like one of the other keys (say ``node``), the key keeps its meaning and
``factor.node=`` names the factor.

``state=`` compares exactly, so ``state=failed`` leaves out killed tasks, which the
"failed" tab includes. ``state=failed|killed`` takes both, and the viewer says so when you
filter on one of them alone. Only ``state`` takes alternatives with ``|``.

Aborting
--------

``A`` opens a red dialog before anything happens. It says in numbers what ``scut abort``
will do to *this* campaign: how many tasks are queued or running and will be cancelled in
Slurm (a running one is sent SIGTERM, so it keeps its ``outcome.json``), how many were
never submitted and will be marked ``aborted`` without running, how many were lost and
will be marked ``aborted`` too, and how many have finished and keep their results. It says
what it costs: an aborted campaign is closed for good and cannot be resumed, submitted or
extended, so going on means ``scut build`` for a new campaign and starting over.

You can give a reason, which is kept in ``ABORTED.json`` and shown by ``scut status``, and
you must type ``abort`` before the button works (Esc cancels at any point). The exact
command is shown as it will run, and its output streams in the window. Afterwards the
viewer shows the campaign as aborted: its tasks are in state ``aborted`` (the ``aborted``
tab of ``f``), ``s`` refuses with the remedy, and ``A`` says it is already done. On a
machine without Slurm ``A`` only explains how a local run is stopped, since ``scut abort``
cancels Slurm jobs. When every task has finished there is nothing to abort, and it says so.

.. _view-operations:

Operations on a task
--------------------

``o`` on the highlighted task opens a menu; the key at the start of a line, or Enter on
it, takes it:

``p``
   Copies the path of the task's run directory, to investigate a suspicious run from the
   primary sources.

``c``
   Copies the task's command line, to rerun it by hand.

``l``
   Asks which log to read: its ``stderr``, ``stdout``, scut's own ``events`` file and, on
   Slurm, submitit's logs for its array task, with their sizes, or all of them one after
   the other. The one chosen opens in ``$PAGER``, at its
   end, where a log says what went wrong.

``a``
   Archives the task's run directory. See below.

Archiving every task the table shows is ``z`` on the table itself, not in this menu, since
it is about the filter and not about one task. (It is not ``a``, which would sit beside
``A``, abort.)

Archiving
~~~~~~~~~

An archive is a gzipped tar, the file ``tar czf dump.tgz <rundir>`` would make, for handing
a run to someone else (see :doc:`handoff`),
looking into one job elsewhere, or analysing a subsample on your own machine. The screen asks where to write it and then shows
a progress bar, the share done, the time left and how many entries of how many are written.
The default is a file in ``/scratch/$USER`` if that directory exists and you can write to it,
else in your home directory, always shown as an absolute path. It is never the directory
you started ``scut view`` in, which is often your experiment's repository: a file written
there makes it dirty, and ``scut submit`` checks the code it runs. If you choose a path in a
git repository anyway, the screen says so and writes only when you press Archive a second
time. Besides the run directories it holds the campaign's ``tasks.json``,
so whoever unpacks it can tell what ran; names inside start with the campaign's directory
(``1/...``). A task that has not run has no directory, and is skipped. Pickle files
(``*.pkl``, ``*.pickle``) are always left out, wherever they are: loading one runs code, so
they do not belong in something you send to someone else, and the screen says how many it
left out.

**It composes with the filter.** ``z`` on the table archives the tasks *as filtered*, so to
archive a problematic arm, filter on it (``/`` then ``arm=...``) and press ``z``; to archive a
difficult instance, filter on its path (``input=...``) the same way; with no filter and the
``all`` tab, it archives the whole campaign. The archive screen says what it holds
(``37 tasks (state: failed, filter: arm=solve/*)``) before you confirm. A task added or
finished while the screen is open is not in it: what was shown when you pressed ``z`` is
what is archived.

Things worth knowing before archiving a large campaign:

- The compression runs inside the viewer, on the machine the viewer runs on, using one
  core for as long as it takes. On a login node that is a shared resource: for a campaign
  of many gigabytes, archive from inside a job instead (``tar`` in an ``sbatch`` script),
  or one arm at a time.
- It reads every file once, which on a cluster filesystem is slow for many small files
  (the progress bar counts entries, not bytes, since counting bytes would mean a second
  ``stat`` of each).
- Esc cancels it and removes the half-written file. An existing file is never
  overwritten (the screen says so and lets you choose another name), and a name inside one
  of the directories being archived is refused.

Copying
~~~~~~~

Copying a path or a command uses an OSC 52 escape sequence, which your *terminal emulator*
turns into a clipboard write. Over a bare SSH connection that is all it
takes: nothing on the cluster needs installing, and no X11 forwarding. ``scut`` cannot see
whether your terminal obeyed, since there is no reply, so the message says "sent", not
"copied". If the paste is empty:

- **The terminal must support it, and may need to be told to allow it.** kitty, WezTerm,
  foot, Alacritty, Windows Terminal and Ghostty do; iTerm2 has a switch ("Applications in
  terminal may access clipboard"); GNOME Terminal and other VTE-based terminals, and macOS's
  Terminal.app, do not. Which is the cause is not something ``scut`` can tell from the
  cluster side.
- **Inside tmux**, tmux sits between the two and drops the request unless ``set -g
  set-clipboard on`` is in ``~/.tmux.conf`` (its default, ``external``, ignores programs
  inside it). ``scut`` checks this when ``$TMUX`` is set and says so in the notification.
  Local tmux on your laptop and tmux on the cluster each need it if you nest them.
- **Otherwise**, the command is shown in full under "command" in the details view: select
  it with the mouse (hold Shift to bypass Textual's mouse handling).

What it costs
-------------

It only reads: nothing it shows is stored anywhere but in the campaign's files and Slurm,
so quit and reopen it whenever. (Archiving writes the archive you ask for, and nothing in the campaign.) It asks ``squeue``
once per refresh (never more often than every 30 s, whatever you press) and ``sacct`` only
about tasks that have newly gone missing; ``--no-slurm`` asks neither.

Opening it on a campaign that has ended reads two files: the campaign's
:doc:`summary <postprocess>`, which has every started task's outcome, and ``tasks.json``.
The viewer then says how many outcomes came from the summary, since they are as of when it
was written; a task added or run again since, and a task whose outcome the summary lacks,
is read from its run directory. Without a summary (a campaign still running, one from
before summaries, or ``summary = false``), opening it on a large campaign means reading one
``outcome.json`` per task, which on a busy cluster filesystem can take minutes. The table appears as soon as ``tasks.json`` is read,
its states fill in from the top as the outcomes arrive (a task not read yet says
``reading``), and the summary shows how far the read has got; the counts and the arms'
progress come at the end. A refresh that is still reading when the next one is due is left
to finish, not doubled.
