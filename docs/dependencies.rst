======================
Dependencies and halts
======================

A campaign once ran against a solver build other than the one intended. Its command ran
``main.py``, ``main.py`` called ``minizinc``, and ``minizinc`` found the solver through its own
registry, so nothing in the config said which build that was, and nothing could notice. You
**declare** such a dependency, and ``scut`` pins the campaign to what it finds at ``build``:

.. code-block:: toml

   [dependency.pumpkin]
   git  = "${pumpkin_repo}"                                # the source: pinned to its commit
   file = "${pumpkin_repo}/target/release/pumpkin-solver"  # the binary built from it

   [dependency.minizinc-solvers]
   command = ["minizinc", "--solvers-json"]                # which solver minizinc picks

There is no hash to copy anywhere. ``scut build`` logs what it pinned, and ``scut plan`` shows
it again:

.. code-block:: text

   dependency pumpkin: commit 5fabb54bf0b5 (v0.5.0-33-g5fabb54b), file sha256 0cfbbe3a3bf9
   dependency minizinc-solvers: command output sha256 69b486c53b2b

Checked before anything runs
============================

From then on, ``scut submit``, ``scut submit --local``, a scheduled run (when you schedule it,
and again when it fires) and ``scut build --extend`` fingerprint every dependency again, and
**refuse** if any differs, listing all of them with both values. A scheduled run that refuses
records ``failed``, with the reason. There is no override: restore what was recorded, or
``scut build`` a new campaign. A rebuild is cheap and never overwrites, and one campaign
should mean one set of dependencies.

.. _halts:

Checked while it runs: halts
============================

A Slurm campaign can wait in the queue for days after ``submit``, and a
dependency rebuilt in that time would make its remaining tasks run something else: half the
campaign on one version, half on another, and nothing to say which half is which. So every
run hashes each ``file`` dependency, and the wrapper itself, again: before the program starts,
and after it exits, since a program may start the dependency minutes into its run. On Slurm,
the node also checks that the scut it imported is the one that submitted (by hashing three of
its files). A read that **fails** is not a change: a node's view of ``/home`` or ``/scratch``
can fail once and work a moment later. So a failed read of a dependency, of the wrapper, of
scut's own files, of the halt file or of a declared product is tried again a few times, and if
it keeps failing, that one task **fails** with exit code 74 and ``unreadable`` in its
``outcome.json`` (saying what, and the error) instead of halting the campaign, since nothing
shows that anything changed. If the program had already run, its own exit code is kept as
``program_exit_code`` and the run is not ``produced``. A file that is gone, or whose content
differs, is still a change. The first run to
find a change **halts the campaign**: it writes ``HALTED.json`` next to ``tasks.json``, saying
what changed, on which node, when, and both hashes, and exits with code 75. Every later run
finds that file and exits at once, starting nothing; on Slurm, the queued tasks drain within
seconds each. You hear of it through a ``campaign.halted`` alert and ``scut status``.

Halted tasks go back to ``pending``, since nothing ran, or what ran ran against something else.
A run that saw the change happen is not ``produced``, and its task keeps
``dependency_changed: true`` through the rerun, as evidence. Restore what changed, and the
next ``scut submit`` (or ``--local``) checks it, moves ``HALTED.json`` to ``halts/<time>.json``
and carries on; if it is still changed, ``submit`` refuses and says what the halt recorded.
If the change was intended, ``scut build`` a new campaign; the old one stays halted. Each
run's ``outcome.json`` records the hashes it ran with. ``git`` and ``command`` dependencies are
checked at ``submit`` only: a compute node may have neither git nor the tools.

The three kinds
===============

Each kind answers one question:

- ``git``: **is the source the same?** ``build`` records the full hash of the commit checked out,
  and the campaign is pinned to it. What is checked later is the **content** of the work
  tree, as its difference from that commit: changes to tracked files, and untracked files that
  are not ignored (build output usually is). Another commit checked out, an edit, or a new
  file are all differences. The path may be anywhere in the repository; the whole
  repository counts.
- ``file``: **are these bytes the same?** The sha256 of one file. Use it for a compiled binary:
  a commit does not prove that the binary was rebuilt from it, so a compiled dependency
  wants ``git`` and ``file`` together.
- ``command``: **does this probe print the same?** The sha256 of an argv's stdout. It
  identifies what the output identifies, and no more, so it is for what is *chosen* at run
  time rather than stored in one place: ``minizinc --solvers-json`` says which solvers are
  registered and where their executables are, not what is in them, so pair it with ``file``.
  Output that varies by itself (a timestamp) makes every check fail. It runs where ``build``
  and ``submit`` run, never on a compute node, in the current directory, so give it absolute
  paths.

Script-based dependencies
=========================

**A script-based dependency** (say, a Python project run with ``uv run``) is its work tree:
declare ``git`` alone. Its environment is pinned by its lock file, which is part of that work
tree, provided the command runs it with ``uv run --frozen`` (or ``--locked``), so that the
environment is synced from the lock rather than the lock being updated.

.. code-block:: toml

   [dependency.lifting]
   git = "${project_dir}"    # main.py, its modules and uv.lock

Pinning and dirty work trees
============================

**Pinning to a version you name.** Add ``expect`` (only with ``git``) to make ``build`` refuse a
work tree that is not at that version: a tag (``expect = "v0.3.0"``), or any revision git
resolves, such as a hash prefix. Without it, the campaign is still pinned to whatever
``build`` found; ``expect`` only moves the check to the moment you build.

**Dirty work trees are refused** at ``build``, since no commit reproduces them. Commit or stash
the changes. Untracked files you don't want to commit (results, scratch) can be ignored in
that checkout alone by listing them in its ``.git/info/exclude``; an ignored file is not
checked at all, so only do that for files the experiment does not read. If the campaign
really need not be reproducible, ``scut build --allow-dirty`` records it anyway, with a
warning, and ``scut plan`` marks the dependency ``DIRTY``. Later checks then compare the changes
themselves, by hash, so the dirt cannot change either. This holds with ``expect`` too: the
commit must still be the one ``expect`` names, and the changes on top are allowed and recorded.

Only **declared** dependencies are checked. ``scut`` does not guess them from ``PATH``, which would
be unreliable and hard to review. A ``tasks.json`` from before this feature has no
``dependencies`` and is not checked.
