=========
Campaigns
=========

A campaign's record is its numbered directory, and that usually lives away from
the repository it was built from: on ``/scratch``, or wherever the config's
``experiment_root`` points. So nothing can find "the campaigns of this project"
by looking at the project. scut therefore keeps a registry of the campaigns you
build on each machine, in ``~/.local/state/scut/campaigns/``.

What is in it
=============

``scut build`` adds one file per campaign it writes, named after a hash of its
``tasks.json`` path:

.. code-block:: json

   {
     "tasks_path": "/scratch/you/experiments/3/tasks.json",
     "config": "/home/you/lifting/sweep.toml",
     "host": "login01",
     "built_at": "2026-11-07T18:02:11+01:00",
     "scut_version": "0.6.1"
   }

It records where a campaign is, never how far it got: that is read from the
campaign itself each time, so the two cannot disagree. ``scut build --extend``
adds no entry, since the campaign it extends is already there.

Who reads it
============

- ``scut agent-help`` (its briefing) lists the campaigns whose config is in the
  current checkout, with their task counts and whether they are halted
  (:doc:`../agents`).
- Anything that wants to show "your campaigns" can read the same files: each is
  plain JSON, and ``scut.campaigns`` reads them for Python.

A campaign built on another host is listed with that host and its build time
only: its paths mean nothing on this machine.

Forgetting a campaign
=====================

- **Deleted it?** A campaign whose ``tasks.json`` is gone from the host that
  built it drops out of every listing; its entry stays until you delete it.
- **Want it out of the listings** but kept on disk: delete its file in
  ``~/.local/state/scut/campaigns/``. ``grep -l`` on the tasks path finds it.
- Deleting the whole directory forgets every campaign; nothing else depends
  on it.

Why one file per campaign
=========================

As for the alert store: on a cluster the home directory is a network
filesystem, where creating a file and renaming it into place are atomic and
appends from several hosts are not (:ref:`invariant 3 <invariants>`). A
registry that cannot be written is a warning, and the build goes on; an entry
that cannot be read is skipped.
