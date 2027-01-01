"""Alerts: what scut noticed while nobody was watching, kept until someone has seen it.

An alert is one JSON file in a per-user store, ``$XDG_STATE_HOME/scut/alerts/``
(by default ``~/.local/state/scut/alerts/``).  The store works like an outbox:
emitting an alert only records it, and showing or pushing it is a separate
step, done by whichever process can: the emitting one, if it has a channel, and
the banner of any later scut command.  On a cluster the home directory is
shared by the login and compute nodes, so a node can emit too.

Design choices worth knowing about:

* **One file per alert, named by the hash of its key.**  Appending to a shared
  log is not atomic across machines over NFS; creating one file is.  Several
  observers of one event (a runner and a later ``scut submit``, say) build the
  same key, so they converge on one alert.
* **Emitting never overwrites.**  The record is written to a temporary file and
  then hard-linked to its final name, which fails if that name exists.  A rename
  would silently replace an alert that had already been acknowledged.
* **Alerts never break the thing that emitted them.**  A full disk or an
  unwritable store is a logged warning; the run or command goes on.
* Acknowledged alerts older than `PRUNE_AFTER` are removed whenever the store
  is written, so it does not grow without bound.
* **Pushing is `delivery`'s.**  A new alert is pushed at once by the process
  that emitted it, to the channels in the user's ``alerts.toml``; a push that
  failed is retried by the banner of later commands.

``wrap.py`` does not emit: it is stdlib-only.  It writes its campaign files,
and scut code turns those into alerts.

The package, from the bottom up (each module imports only those above it, and
`scut.markup` and `scut.writers`, the document tree a mail is made of):

* `details`: what each kind of alert says (its typed ``detail``), as text and as markup.
* `kinds`: `Severity` and the `CATALOGUE` of kinds.
* `record`: `Alert`, one alert as stored.
* `store`: the store's files: created, read, acknowledged, pruned.
* `mute`: muting a campaign.
* `messages`: what a push says, a few lines or a whole mail.
* `channels`: desktop, mail, webhooks, a command; each one's `send`.
* `settings`: ``~/.config/scut/alerts.toml``, read and validated into channels.
* `delivery`: pushing an alert to its channels, retrying, giving up.
* `emitters`: the alerts scut emits, each built in one place.
* `banner`: what every command shows on stderr.

What the rest of scut calls about the store is re-exported here, so that
``alerts.emit(...)`` and ``alerts.load_all()`` read as before; setting up and
pushing are asked of their modules by name (``from scut.alerts import settings``).
"""

from __future__ import annotations

from .banner import banner
from .delivery import retry_pushes
from .details import (
    ArrayFinished,
    CampaignFinished,
    CampaignRef,
    CampaignStarted,
    FailedRun,
    OomRun,
    PostprocessEnded,
    ScheduleEnded,
    UnknownDetail,
    WrapperUnstarted,
)
from .emitters import (
    array_finished,
    campaign_finished,
    campaign_halted,
    campaign_started,
    emit,
    postprocess_ended,
    schedule_ended,
    wrapper_unstarted,
)
from .kinds import CATALOGUE, Severity
from .mute import MUTE_FILE, is_muted, mute, unmute
from .record import SUBJECT_MAX, Alert
from .store import (
    PRUNE_AFTER,
    ack,
    alert_id,
    find,
    first_time,
    load_all,
    prune,
    rewrite,
    store_dir,
    unacknowledged,
)

__all__ = [
    "CATALOGUE",
    "MUTE_FILE",
    "PRUNE_AFTER",
    "SUBJECT_MAX",
    "Alert",
    "ArrayFinished",
    "CampaignFinished",
    "CampaignRef",
    "CampaignStarted",
    "FailedRun",
    "OomRun",
    "PostprocessEnded",
    "ScheduleEnded",
    "Severity",
    "UnknownDetail",
    "WrapperUnstarted",
    "ack",
    "alert_id",
    "array_finished",
    "banner",
    "campaign_finished",
    "campaign_halted",
    "campaign_started",
    "emit",
    "find",
    "first_time",
    "is_muted",
    "load_all",
    "mute",
    "postprocess_ended",
    "prune",
    "retry_pushes",
    "rewrite",
    "schedule_ended",
    "store_dir",
    "unacknowledged",
    "unmute",
    "wrapper_unstarted",
]
