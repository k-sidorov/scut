"""Delivering alerts to the channels: at once, then retried, then given up on.

Delivery is at-least-once: the process that emits an alert pushes it at once,
and a failed push is retried by later scut commands (at most every
`RETRY_EVERY`) until `GIVE_UP_AFTER` has passed since the alert, when the
record says it gave up.  A duplicate push is a nuisance; a lost one is the
silent failure alerts exist to remove.  Nothing here is ever fatal to the run
or command that triggered it.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta

from loguru import logger

from scut import clock
from scut.config import ScutError

from . import settings, store
from .channels import DeliveryError
from .details import UnknownDetail
from .kinds import Severity
from .record import Alert, DeliveryFailure
from .settings import AlertsConfig

RETRY_EVERY = timedelta(minutes=5)
GIVE_UP_AFTER = timedelta(hours=24)


def deliver(
    alert: Alert, cfg: AlertsConfig, *, current: datetime | None = None, retrying: bool = False
) -> Alert | None:
    """Push `alert` to every channel it is due on.

    -> the alert with its delivery record updated, or None if nothing was tried.
    Due: the alert is not muted (`alerts.mute`), its severity is at least the
    channel's `min_severity`, it has not reached the channel yet, and the
    channel was not given up on.  With
    `retrying`, a channel that failed is tried again only `RETRY_EVERY` after
    its last attempt, so a dead webhook does not slow down every command.
    """
    if alert.muted:
        return None
    current = current or clock.now()
    changed = False
    delivered = dict(alert.delivered)
    failures = dict(alert.failed_deliveries)
    for name, channel in settings.channels(cfg):
        if alert.severity < channel.min_severity:
            continue
        if name in delivered:
            continue
        failed = failures.get(name)
        if failed and failed.gave_up:
            continue
        if retrying and failed and current - datetime.fromisoformat(failed.last) < RETRY_EVERY:
            continue
        changed = True
        stamp = clock.iso(current)
        try:
            channel.send(alert)
        except DeliveryError as e:
            logger.warning(f"could not push alert {alert.id[:12]}: {e}")
            failures[name] = DeliveryFailure(
                first=failed.first if failed else stamp, last=stamp, error=str(e)
            )
            continue
        delivered[name] = stamp
        failures.pop(name, None)
    if not changed:
        return None
    return replace(alert, delivered=delivered, failed_deliveries=failures)


def give_up_if_due(alert: Alert, current: datetime) -> Alert | None:
    """Stop retrying an alert older than `GIVE_UP_AFTER`.

    -> the alert with its failures marked as given up, or None if none changed."""
    if current - datetime.fromisoformat(alert.at) < GIVE_UP_AFTER:
        return None
    failures = dict(alert.failed_deliveries)
    for name, failed in alert.failed_deliveries.items():
        if not failed.gave_up:
            failures[name] = replace(failed, gave_up=True)
            logger.warning(
                f"gave up pushing alert {alert.id[:12]} to {name} after "
                f"{GIVE_UP_AFTER}: {failed.error}"
            )
    if failures == alert.failed_deliveries:
        return None
    return replace(alert, failed_deliveries=failures)


def _config() -> AlertsConfig | None:
    """The push config, or None without one; a broken one is a warning, here."""
    try:
        return settings.load()
    except ScutError as e:
        logger.warning(f"alerts are not pushed: {e}")
        return None


def push(alert: Alert) -> Alert:
    """Deliver a new alert to the configured channels at once (see `deliver`).

    -> the alert as it now stands, with its delivery record."""
    if alert.muted:
        return alert
    cfg = _config()
    if cfg is None:
        return alert
    updated = deliver(alert, cfg)
    if updated is None:
        return alert
    _save_delivery(updated)
    return updated


def _save_delivery(alert: Alert) -> None:
    try:
        store.rewrite(alert)
    except OSError as e:  # the push happened; only its record is lost
        logger.warning(f"could not record the delivery of alert {alert.id[:12]}: {e}")


def retry_pushes(current: datetime | None = None) -> None:
    """Retry pushes that failed, for unacknowledged alerts younger than
    `GIVE_UP_AFTER`; mark older ones as given up."""
    cfg = _config()
    if cfg is None:
        return
    current = current or clock.now()
    for a in store.unacknowledged():
        if current - datetime.fromisoformat(a.at) >= GIVE_UP_AFTER:
            updated = give_up_if_due(a, current)
        else:
            updated = deliver(a, cfg, current=current, retrying=True)
        if updated is not None:
            _save_delivery(updated)


def try_all(cfg: AlertsConfig) -> dict[str, str]:
    """Push a made-up alert to every channel, whatever its `min_severity`.

    For ``scut alerts test``: setting up a webhook or a mailer is the step
    that goes wrong, and an alert you were waiting for is the wrong way to
    find out.  Nothing is recorded in the store.  -> channel -> "ok" or why not.
    """
    # "test" is not in the catalogue, so the subject is the one given here.
    alert = Alert(
        id="0" * 64,
        key="test",
        kind="test",
        severity=Severity.INFO,
        at=clock.iso(clock.now()),
        host=os.uname().nodename,
        detail=UnknownDetail({"note": "if you can read this, this channel works"}),
        unknown={"subject": "scut: a test alert (scut alerts test)"},
    )
    out = {}
    for name, channel in settings.channels(cfg):
        try:
            channel.send(alert)
        except DeliveryError as e:
            out[name] = str(e)
        else:
            out[name] = "ok"
    return out
