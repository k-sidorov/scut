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
- **Each event is one alert**, however many processes notice it: an alert's file is named
  after the event, and created only if it does not exist yet. ``scut alerts kinds`` lists
  every kind.
- The banner goes to stderr only, so ``--json`` output stays one object. Read-only commands
  (``plan``, ``status``, ...) may write to the alert store, by recording or acknowledging an
  alert; they still never write ``tasks.json``.

.. _alerts-issued:

Who issues an alert, with no daemon
-----------------------------------

Nothing of scut keeps running to watch a campaign: login nodes are shared, and a
process left polling there gets killed and reported. An alert is recorded, and pushed to your channels, by a scut process that is
running anyway, at the moment it notices the event. There are four such processes:

**The job of the task that finishes.** On Slurm, every array task runs scut's
``run_one`` inside its own job: it starts the wrapper, waits for it, and, once the
wrapper has written the run's ``outcome.json``, takes a numbered ticket under
``<campaign>/finished/`` (:ref:`below <alerts-on-slurm>`). The task that takes the last
ticket of its array records ``array.finished``; the one that takes the last ticket of
the campaign records ``campaign.finished``. The first task of the campaign to start,
before its program runs, records ``campaign.started``. Each pushes its alert from the node, in the
same job, before the job ends: that is why these arrive within seconds of the last
program exiting, with no process left behind. A task whose run halts the campaign
records ``campaign.halted`` the same way. The wrapper itself never records alerts: it
is standard-library only, and writes files that scut reads.

**A wrapper that never started.** The interpreter recorded at build is checked on the
login node, and may still not run on a compute node. The job then writes the task's
``outcome.json`` itself, so the task is ``failed`` and not left ``submitted``, and records
``wrapper.unstarted``, once per campaign and interpreter. Rebuild with a Python that runs
there.

**The postprocess hook.** Its job, on the node, records ``postprocess.finished`` when the
hook succeeded and ``postprocess.failed`` when it did not (:doc:`../postprocess`), after
its result is in place. A hook that did not run (a halted or cancelled campaign) records
nothing. It is also where scut tells you what it noticed only once the work was done: tasks
that exited 0 although Slurm ended a step of their job ``OUT_OF_MEMORY`` are listed in the
alert's ``detail.oom``, and make a ``postprocess.finished`` a warning. A campaign with no
hook command gets an alert only for that.

**The local runner.** ``scut submit --local``, run by you or by a systemd timer, records
``campaign.finished`` when its last task ends, ``campaign.halted`` when a run halts, and
for a timed run how it went: ``schedule.done``, ``failed``, ``interrupted``, ``halted``,
or ``missed`` when it started too late to run (``--grace``, :doc:`../local`).

**Any later scut command.** Every command ends with the banner, and the banner looks
for what nobody could have recorded at the time: a timed run that died without
recording an end (``schedule.lost``), or a timer that never fired at all
(``schedule.missed``).
It also retries pushes that failed, at most every 5 minutes, for a day. ``scut submit``
on Slurm also settles the campaign from the runs' ``outcome.json`` files and records
``campaign.finished`` if the nodes have not, as a fallback (the alert is the same
event, so it is recorded once).

What that means in practice:

- An alert from a node reaches you only on a channel that works from a node. Compute
  nodes usually have no network, so ``[mail]`` (through the node's ``mail``) gets
  through, and webhooks do not: they fail there, and go out when you next run a scut
  command on the login node. If you run none, they wait.
- An event that no process sees is not alerted until one does: a task killed by Slurm
  or lost with its node never reaches its ticket, so its array never counts as finished.
  Slurm's own mail covers that case (:ref:`alerts-on-slurm`); issue #16 designs how
  scut will record such tasks.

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
   emoji = false                      # true starts the subject and the body with ✅, ⚠️ or ❌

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
- **A mail says more than a notification.** A desktop notification or a webhook gets a few
  short lines; a mail opens with a sentence on what happened to which campaign, puts what
  failed in tables (failures per node, and each failed run's factors and input), and ends
  with when and where the alert was issued and the command that acknowledges it. With
  ``format = "text"`` each table is a list, one row per line (``- Node: `cmp1`, number of
  failures: 2``), so that it reads the same in any font; ``"html"`` sends real tables,
  with that text as the plain alternative.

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

- ``campaign.started``: the first task of the campaign to begin running mails which task
  it was and on which node. Arrays can wait in the queue for hours; this tells you when
  the campaign stops waiting and starts being worked through. It is sent once per
  campaign (a later ``build --extend`` does not send it again), and it is ``info``, so
  set ``min_severity = "info"`` to receive it.
- ``array.finished``: the last task of each array mails how many of its tasks failed,
  **per node**, and which runs failed: their factors and inputs. Failures piling up on one node are a
  broken node, which no single failed run shows.
- ``campaign.finished``: the last task of the whole campaign mails the final counts.

These go out within seconds of the event, from the job of the last task, with scut's own
subject and body (:ref:`alerts-issued`). Which task is last is settled with numbered ticket files under ``<campaign>/finished/`` (see
``scut.tally``), since several nodes finish at once and their view of a directory can lag.
The first task to start is settled the same way, by creating the file
``<campaign>/started``: the file server lets only one task create it.
``finished/`` and ``started`` are only alerting's scratch space: the record of each run stays its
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
- There is no ``mail_user``, and scut never passes ``--mail-user``: Slurm mails whatever
  address your cluster associates with your account. That is the only behaviour scut can
  rely on everywhere, because clusters disagree. DelftBlue rejects ``--mail-user`` and
  always mails your TU Delft address; other clusters accept it, require it, or ignore it,
  and scut has no reliable way to tell which from the machine. Check where your
  cluster's Slurm mail goes (its documentation, or one ``mail = "all"`` test campaign)
  before relying on it.
