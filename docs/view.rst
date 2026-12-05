Viewing a campaign
==================

``scut view`` is ``scut status --watch`` full-screen, with every task in a table. It
needs Textual, which is an optional extra, so ``scut --help`` and every other command stay
fast without it:

.. code-block:: bash

   uv tool install 'scut-cli[tui] @ git+ssh://git@github.com/k-sidorov/scut'   # the viewer needs Textual
   scut view                    # experiments/latest/tasks.json

What it shows
-------------

- Before anything has run it shows the plan: every task, and the full command line of the
  one under the cursor. ``/`` filters (``arm=run/seed=1``, ``set=hard``, ``state=failed``,
  or words of the task id), so checking one task per arm takes a few keys.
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
  ``l`` opens its log in ``$PAGER``.
- Tabs (``t``): which node ran how many tasks of each arm, and the campaign's local
  schedules.
- ``s`` runs ``scut submit`` (or, on your own machine, a local run that carries on after
  you quit), and ``c`` runs ``scut collect``, each after showing you the command.
- ``A`` (capital) runs ``scut abort``, on a Slurm machine, and is the one key that cannot be
  taken back; see below.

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

Copying
-------

``c`` in a task's details copies its command with an OSC 52 escape sequence, which your
*terminal emulator* turns into a clipboard write. Over a bare SSH connection that is all it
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
- **Otherwise**, the command is shown in full under "command" in the same view: select it
  with the mouse (hold Shift to bypass Textual's mouse handling).

What it costs
-------------

It only reads: nothing it shows is stored anywhere but in the campaign's files and Slurm,
so quit and reopen it whenever. On a cluster, run it inside ``tmux``. It asks ``squeue``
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
