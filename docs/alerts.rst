======
Alerts
======

Some things happen while nobody is watching: a campaign finishes, a timed run fails, a
timer never fires because the machine was off. scut records each as an **alert**, in a
per-user store (``~/.local/state/scut/alerts/``, one file per alert), and every scut command
ends by showing the unacknowledged ones on stderr:

.. code-block:: text

   scut: 2 unacknowledged alert(s):
     warning lift#3: finished, 5980 of 6000 done, 20 failed
     error   lift#4: timed run lost, started and never recorded an end
     `scut alerts` lists them; `scut alerts ack ID` or `--all` clears them

.. code-block:: bash

   scut alerts            # the unacknowledged ones (--all: every one; --json for scripts)
   scut alerts ack 3f2a   # an id, or a unique prefix of one; or --all
   scut alerts show 3f2a  # one alert in full, and what its kind means
   scut alerts kinds      # every kind of alert, its severity, and what it means

- **Warnings and errors stay until you acknowledge them.** A campaign that finished with
  nothing failed is ``info``: shown once, then acknowledged by itself.
- **What is recorded:** ``campaign.finished`` (by ``scut submit`` on Slurm once the last task has
  reported, by the local runner otherwise), ``campaign.halted`` (by the node or local run
  that halted it), and for a timed local run ``schedule.done``, ``failed``, ``interrupted``,
  ``halted`` and ``missed``. A run that died without recording an end
  (``schedule.lost``), or a timer that never fired, is noticed by the next scut command on
  that machine. ``scut alerts kinds`` lists the full catalogue.
- **Each event is one alert**, however many processes notice it: an alert's file is named
  after the event, and created only if it does not exist yet.
- The banner goes to stderr only, so ``--json`` output stays one object. Read-only commands
  (``plan``, ``status``, ...) may write to the alert store, by recording or acknowledging an
  alert; they still never write ``tasks.json``.

.. _alerts-toml:

Configuring alerts: ``alerts.toml``
-----------------------------------

To be pushed alerts, write ``~/.config/scut/alerts.toml``. It is yours, not the
experiment's: it holds addresses and webhook URLs, which do not belong in a ``sweep.toml``
you share with coauthors, and each machine (your laptop, the cluster) has its own.

.. code-block:: toml

   [desktop]                          # a desktop notification (notify-send)

   [mail]                             # through the `mail` command; on DelftBlue, /bin/mail
   to = "you@tudelft.nl"
   format = "text"                    # or "html" (sent through sendmail)
   emoji = false                      # true starts the subject with ✅, ⚠️ or ❌

   [[webhook]]                        # ntfy: install the app, subscribe to a topic nobody
   url = "https://ntfy.sh/scut-7f3a9c2e41"   # can guess; the topic name is the password
   format = "ntfy"

   [[webhook]]                        # a Slack or Mattermost incoming webhook, its URL
   url_file = "secrets/slack"         # in a file of its own, next to this one (see below)
   format = "text"                    # "json" posts the alert record as it is

   [[command]]                        # anything else (Matrix, Telegram, a sound...): the
   argv = ["/home/you/bin/scut-alert"]  # alert as JSON on stdin; never run through a shell
   min_severity = "error"

- **Success is opt-in.** Every channel above takes ``min_severity``, ``warning`` by default;
  set ``"info"`` to also hear about campaigns that finished cleanly. ``[slurm]`` (see
  :ref:`alerts-on-slurm`) is the exception: its ``mail = "failures"`` or ``"all"`` plays that
  part, since Slurm, not scut, decides when it mails.
- ``scut alerts test`` pushes a test alert to every channel and says which ones work. Run
  it once after editing the file, not when you are waiting for a real alert.
- **The process that notices an event pushes it at once.** A push that fails is retried by
  your later scut commands, at most every 5 minutes, for a day; the alert's record then
  says it gave up. Pushes never fail the run or command that made them, and logs never
  print a webhook URL in full.
- Without the file, nothing is pushed and the banner is all there is.
- On a cluster, compute nodes usually have no network, so webhooks only go out from the
  login node, when a scut command runs there. ``[mail]`` works from the nodes too.
  ``[desktop]`` only works on a cluster if you forward notifications over ssh; ``scut alerts test`` mentions it, and otherwise scut leaves it to you.

Keeping the secrets secret
~~~~~~~~~~~~~~~~~~~~~~~~~~

A webhook URL is a password: whoever has it can post to your channel (or, for ntfy, read
it). Two kinds of reader can get at it, and each needs its own defence:

- **Other people on the same machine: file permissions.** Keep the URL in a file of its
  own with ``url_file`` (relative to ``alerts.toml``, or ``~/...``) and ``chmod 600`` that file.
  Home directories on a shared cluster are often readable by your whole group;
  ``scut alerts test`` warns about any file holding a URL that others can read. With the
  URL in its own file, the rest of ``alerts.toml`` can also be shown to someone, or kept in a
  dotfiles repository, without the secret. Environment variables are not offered, on
  purpose: Slurm copies your shell's environment into every job, a timed run's systemd
  service never sees it, and every program scut starts would inherit it (see
  `systemd's notes on credentials <https://systemd.io/CREDENTIALS/>`__ and
  `OWASP's Secrets Management Cheat Sheet <https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html>`__).

- **An AI agent working for you: the agent's own rules.** File permissions do nothing
  here: the agent runs as you, so whatever you can read, it can read, ``url_file`` and
  ``chmod 600`` included. ``scut agent-help`` tells agents not to touch ``~/.config/scut``,
  which works most of the time. For Claude Code, a rule in ``~/.claude/settings.json``
  enforces it:

  .. code-block:: json

     { "permissions": { "deny": ["Read(~/.config/scut/**)", "Edit(~/.config/scut/**)"] } }

  It stops the agent's file tools and the shell commands Claude Code recognises (``cat``,
  ``sed``, ``tee``, redirections), but not scut, which still reads its config when it pushes.
  Without it, the first ``scut agent-help`` an agent runs asks the agent to recommend it to
  you. It is not watertight: a script the agent writes (``python3 -c 'open(...)'``) is not
  stopped. Claude Code's sandbox (``sandbox.filesystem.denyRead``) would stop that too, but
  also scut when the agent runs it, so alerts from those runs would not be pushed. See
  `Claude Code's permissions <https://code.claude.com/docs/en/permissions>`__ and
  `sandboxing <https://code.claude.com/docs/en/sandboxing>`__.

Muting a campaign
-----------------

A smoke test, or a throwaway campaign an agent runs overnight, should not wake you up:

.. code-block:: bash

   scut alerts mute            # the latest campaign; or give its tasks.json
   scut alerts unmute

A muted campaign's alerts are still recorded, and ``scut alerts`` lists them, marked
``(muted)``, but they are pushed on no channel, the banner does not show them, and arrays
submitted while it is muted get no Slurm job mail. That holds for everything that alerts
about it: local and timed runs, the compute nodes, a later ``scut submit``. The mute is a
file in the campaign's directory, ``MUTED.json``, so ``ls`` shows it and it goes when the
campaign does; ``scut status`` and ``scut submit`` say when a campaign is muted. Unmuting
affects what happens next: alerts recorded while muted are not pushed afterwards, and
arrays already queued keep the mail setting they were submitted with.

.. _alerts-on-slurm:

On Slurm
--------

Compute nodes usually have no network, but they can send mail: on DelftBlue, ``/bin/mail``
works from a node and arrives from your own address. So with ``[mail]`` in
``~/.config/scut/alerts.toml`` (on the cluster), the nodes tell you themselves:

- ``array.finished``: the last task of each array mails how many of its tasks failed,
  **per node**, and which run directories to look in. Failures piling up on one node are a
  broken node, which no single failed run shows.
- ``campaign.finished``: the last task of the whole campaign mails the final counts.

These go out within seconds of the event, with scut's own subject and body. Which task
is last is settled with numbered ticket files under ``<campaign>/finished/`` (see
``scut.tally``), since several nodes finish at once and their view of a directory can lag.
``finished/`` is only alerting's scratch space: the record of each run stays its
``outcome.json``, and ``tasks.json`` is still only written by ``scut submit``. With
``min_severity = "warning"`` (the default), only arrays with failures mail.

What the nodes cannot report is a task that never got to its end: a failed node, or a job
killed at its time limit. Its array then never counts as finished. That is what Slurm's
own job mail is for. Each job array is named after its campaign and the tasks it holds,
``lift-v3:1-1000/6000`` (experiment ``lift``, campaign 3, tasks 1 to 1000 of 6000), which is
what ``squeue`` and ``sacct`` show, and Slurm's mail for an array carries that name:

.. code-block:: toml

   [slurm]                  # in ~/.config/scut/alerts.toml
   mail = "failures"        # an array mails if any of its tasks failed; "all": also when none did

- One mail per array (at most 1000 tasks), not per task. ``[mail]`` plus
  ``mail = "failures"`` is the pairing to use: scut's mails for what finished, Slurm's for
  what was killed.
- Without ``[slurm]``, Slurm sends no mail.
- Slurm writes these mails itself, so ``[slurm]`` takes no ``min_severity``, and ``[mail]``'s
  ``format`` and ``emoji`` do not apply to them.
- There is no ``mail_user``: DelftBlue refuses ``--mail-user`` and always mails your TU Delft
  address.
