=======================
Your settings and state
=======================

A campaign keeps its own record in its numbered directory
(:doc:`../on-disk`). A few things belong to *you* instead, not to any one
campaign: where you want to be told about events, what happened while nobody
watched, and which campaigns you have built on this machine. scut keeps those
in your home directory, in the usual places for per-user settings and state,
and nowhere else.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Where
     - What, and who writes it
   * - ``~/.config/scut/alerts.toml``, and the ``url_file`` secrets it names
     - Where alerts are pushed: mail, desktop, webhooks, a command, Slurm's
       own mail. Written by you, never by scut; read whenever an alert is
       pushed. :doc:`alerts`
   * - ``~/.local/state/scut/alerts/``
     - The alert store: one file per event, and when you acknowledged it.
       Written by whichever scut process notices the event. :doc:`alerts`
   * - ``~/.local/state/scut/campaigns/``
     - The campaign registry: one file per campaign ``scut build`` wrote on
       this machine, and where. :doc:`campaigns`
   * - ``~/.local/state/scut/said-*``
     - One-time notices already given (empty marker files).
   * - ``~/.config/systemd/user/scut-*.{timer,service}``
     - Scheduled local runs, one pair each (:doc:`../local`).
   * - ``~/.claude/skills/scut/SKILL.md``
     - The Claude Code skill, if you installed it (:doc:`../agents`).

Beside each config, ``.scut/variables.toml`` remembers the values you typed
at a prompt for that config (:doc:`../config`). It is per checkout, not per
user, and gitignores itself.

``XDG_CONFIG_HOME`` and ``XDG_STATE_HOME`` move ``~/.config`` and
``~/.local/state`` as usual. On a cluster, the home directory is shared by the
login and compute nodes, so a node can record an alert in the same store that
the login node reads. Everything here is one small file per item, created whole
and renamed or linked into place, because that is what a network filesystem
does atomically (:ref:`invariant 3 <invariants>`).

.. toctree::
   :maxdepth: 1

   alerts
   campaigns
