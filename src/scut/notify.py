"""Pushing alerts: the per-user config, and the channels scut delivers itself.

The config is ``$XDG_CONFIG_HOME/scut/alerts.toml`` (by default
``~/.config/scut/alerts.toml``).  It belongs to a person, not to an experiment:
addresses and webhook URLs are personal (a webhook URL is effectively a
secret), while ``sweep.toml`` is committed and shared.  Without the file there
is no push, only the banner.

```toml
[desktop]                         # notify-send
min_severity = "warning"          # the default on every channel but [slurm]; "info": success too

[mail]                            # the `mail` command; works on DelftBlue's nodes
to = "me@example.org"
format = "text"                   # or "html" (through sendmail)
emoji = false                     # true starts the subject with ✅, ⚠️ or ❌

[[webhook]]
url = "https://ntfy.sh/<an-unguessable-topic>"
format = "ntfy"                   # or "json" (the record as is), or "text" (Slack, Mattermost)

[[webhook]]
url_file = "secrets/slack"        # the URL kept in a file of its own (relative to here)
format = "text"

[[command]]                       # anything else: argv, the alert as JSON on stdin
argv = ["/home/me/bin/scut-alert-to-matrix"]
min_severity = "error"

[slurm]                           # Slurm's own job mail on the work arrays
mail = "failures"                 # or "all"; without [slurm], none
```

``scut alerts mute`` silences one campaign on all of these, Slurm's mail
included (`alerts.mute`); this file is for what reaches you at all.

Delivery is at-least-once: the process that emits an alert pushes it at once,
and a failed push is retried by later scut commands (at most every
`RETRY_EVERY`) until `GIVE_UP_AFTER` has passed since the alert, when the
record says it gave up.  A duplicate push is a nuisance; a lost one is the
silent failure alerts exist to remove.  Nothing here is ever fatal to the run
or command that triggered it.

Secrets.  A webhook URL is a bearer credential, so it may live outside
``alerts.toml``, in a file named by ``url_file``: the config can then be shown
or kept in a dotfiles repository without the secret.  This is the file-based
convention of systemd's credentials rather than an environment variable, because environment
variables leak by design here: Slurm copies the submitting shell's environment
into the job (and may store it in its accounting database), a systemd timer
does not have it at all, every child process inherits it, and ``env`` prints
it (https://systemd.io/CREDENTIALS/, "Why not environment variables";
OWASP's Secrets Management Cheat Sheet).  `exposures` names any file holding a
secret that others can read, as ssh does for a private key, since a home
directory on a shared cluster is often readable by a whole group.  Both guard
against other users only: an AI agent runs as the user and reads whatever they
can, so keeping it out is the harness's job (see `scut.agent_help`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from email.header import Header
from email.message import EmailMessage
from html import escape
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from . import clock
from .alerts import Alert, DeliveryFailure, Severity, UnknownDetail
from .config import ScutError

DEFAULT_SEVERITY = Severity.WARNING
WEBHOOK_FORMATS = ("ntfy", "json", "text")
MAIL_FORMATS = ("text", "html")
WEBHOOK_TIMEOUT = 5  # seconds
COMMAND_TIMEOUT = 10  # seconds, also for `mail` and `notify-send`
#: ``[slurm] mail`` -> sbatch's ``--mail-type``.  Slurm sends one summary mail per
#: array either way, not one per task, also for END,FAIL on a mixed array (#10, E1).
SLURM_MAIL_TYPES = {"failures": "FAIL", "all": "END,FAIL"}
RETRY_EVERY = timedelta(minutes=5)
GIVE_UP_AFTER = timedelta(hours=24)

WebhookFormat = Literal["ntfy", "json", "text"]
MailFormat = Literal["text", "html"]

#: The same three ntfy shows for its tags (white_check_mark, warning, x).
SEVERITY_EMOJI = {
    "info": "\N{WHITE HEAVY CHECK MARK}",
    "warning": "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}",
    "error": "\N{CROSS MARK}",
}
#: The colour of the bar beside an HTML mail's subject.
SEVERITY_COLOUR = {"info": "#2e7d32", "warning": "#ed6c02", "error": "#d32f2f"}
#: Where sendmail lives when it is not on PATH, which for /usr/sbin is usual.
SENDMAIL_PLACES = ("/usr/sbin/sendmail", "/usr/lib/sendmail")


@dataclass(frozen=True, slots=True)
class DesktopChannel:
    """``[desktop]`` in ``alerts.toml``: ``notify-send``."""

    min_severity: Severity

    def send(self, alert: Alert) -> None:
        # A user service started by an --at timer inherits the user manager's
        # environment, which has the bus address in a desktop session.
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            raise DeliveryError("desktop: no session bus here (DBUS_SESSION_BUS_ADDRESS unset)")
        urgency = {"info": "low", "warning": "normal", "error": "critical"}[alert.severity.label]
        _run(
            ["notify-send", "--app-name=scut", f"--urgency={urgency}", alert.subject, body(alert)],
            "desktop",
        )


@dataclass(frozen=True, slots=True)
class MailChannel:
    """``[mail]``: the ``mail`` command (``/bin/mail``), which works on a cluster's nodes."""

    to: str
    min_severity: Severity
    #: "text" goes through ``mail``; "html" needs ``sendmail``, since ``mail``
    #: implementations disagree on how (and whether) to set a Content-Type.
    format: MailFormat
    #: Whether the subject starts with the severity's emoji.  Off by default:
    #: some readers find them noise in a mailbox, or their client shows boxes.
    emoji: bool

    def subject(self, alert: Alert) -> str:
        if not self.emoji:
            return alert.subject
        return f"{SEVERITY_EMOJI[alert.severity.label]} {alert.subject}"

    def send(self, alert: Alert) -> None:
        if self.format == "html":
            self._send_html(alert)
            return
        mailer = shutil.which("mail")
        if mailer is None:
            raise DeliveryError("mail: no `mail` command on this machine")
        _run([mailer, "-s", self.subject(alert), self.to], "mail", body(alert) + "\n")

    def _send_html(self, alert: Alert) -> None:
        sendmail = _sendmail()
        if sendmail is None:
            raise DeliveryError(
                'mail: format = "html" needs sendmail, and this machine has none; '
                'use format = "text"'
            )
        msg = EmailMessage()
        msg["To"] = self.to
        msg["Subject"] = self.subject(alert)
        # Plain text first, HTML as the alternative a capable client prefers
        # (RFC 2046, 5.1.4: the last part is the preferred one).
        msg.set_content(body(alert) + "\n")
        msg.add_alternative(html_body(alert), subtype="html")
        # -t: recipients from the headers; -i: a line with a lone "." is not the end.
        _run([sendmail, "-t", "-i"], "mail", msg.as_string())


@dataclass(frozen=True, slots=True)
class WebhookChannel:
    """One ``[[webhook]]``: an HTTP POST."""

    url: str
    format: WebhookFormat
    min_severity: Severity
    #: The file the URL was read from: ``alerts.toml`` itself, or its ``url_file``.
    url_from: Path

    def send(self, alert: Alert) -> None:
        headers = {"User-Agent": "scut"}
        if self.format == "ntfy":
            data = body(alert).encode()
            # Header values are latin-1 on the wire; ntfy decodes RFC 2047 for the rest.
            title = alert.subject
            headers["Title"] = title if title.isascii() else Header(title, "utf-8").encode()
            headers["Priority"] = {"info": "default", "warning": "high", "error": "urgent"}[
                alert.severity.label
            ]
            headers["Tags"] = {"info": "white_check_mark", "warning": "warning", "error": "x"}[
                alert.severity.label
            ]
        elif self.format == "text":
            data = json.dumps({"text": f"{alert.subject}\n{body(alert)}"}).encode()
            headers["Content-Type"] = "application/json"
        else:
            data = json.dumps(alert.to_json()).encode()
            headers["Content-Type"] = "application/json"
        # The scheme is checked to be http(s) when the config is read, not file: or ftp:.
        request = urllib.request.Request(  # noqa: S310 -- see above
            self.url, data=data, headers=headers, method="POST"
        )
        where = f"webhook {redact(self.url)}"
        try:
            with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT):  # noqa: S310 -- see above
                pass
        except urllib.error.HTTPError as e:
            # An HTTPError is also the response, and holds its connection open;
            # left to the garbage collector, that is a ResourceWarning (3.14 shows it).
            e.close()
            raise DeliveryError(f"{where}: HTTP {e.code} {e.reason}") from None
        except urllib.error.URLError as e:
            raise DeliveryError(f"{where}: {e.reason}") from None
        except (TimeoutError, OSError) as e:
            raise DeliveryError(f"{where}: {e}") from None


@dataclass(frozen=True, slots=True)
class CommandChannel:
    """One ``[[command]]``: any program, given the alert as JSON on stdin."""

    argv: list[str]
    min_severity: Severity

    def send(self, alert: Alert) -> None:
        _run(self.argv, f"command {self.argv[0]}", json.dumps(alert.to_json()))


SlurmMailMode = Literal["failures", "all"]


@dataclass(frozen=True, slots=True)
class AlertsConfig:
    """``~/.config/scut/alerts.toml``, validated (see `notify.load`)."""

    desktop: DesktopChannel | None
    mail: MailChannel | None
    webhooks: tuple[WebhookChannel, ...]
    commands: tuple[CommandChannel, ...]
    #: ``[slurm] mail``: Slurm's own job mail on the work arrays, or None for none.
    slurm_mail: SlurmMailMode | None = None


Channel = DesktopChannel | MailChannel | WebhookChannel | CommandChannel


class DeliveryError(Exception):
    """One push that did not go through; the message says why, without secrets."""


# --------------------------------------------------------------------------
# the config
# --------------------------------------------------------------------------


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "scut" / "alerts.toml"


def load(path: Path | None = None) -> AlertsConfig | None:
    """The validated config, or None without one.  A bad one is a `ScutError`."""
    path = path or config_path()
    if not path.exists():
        return None
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ScutError(f"{path}: not valid TOML: {e}") from None
    return validate(raw, path)


def validate(raw: dict[str, Any], path: Path) -> AlertsConfig:
    """``tomllib``'s dict -> `AlertsConfig`; the only place the raw dict is read."""
    _known(raw, {"desktop", "mail", "webhook", "command", "slurm"}, path, "")
    desktop = mail = None
    if "desktop" in raw:
        table = _table(raw["desktop"], path, "desktop")
        _known(table, {"min_severity"}, path, "desktop")
        desktop = DesktopChannel(_severity(table, path, "desktop"))
    if "mail" in raw:
        table = _table(raw["mail"], path, "mail")
        _known(table, {"to", "format", "emoji", "min_severity"}, path, "mail")
        mail_format = table.get("format", "text")
        if mail_format not in MAIL_FORMATS:
            known = ", ".join(MAIL_FORMATS)
            raise ScutError(f"{path}: [mail] format {mail_format!r} is not one of {known}")
        emoji = table.get("emoji", False)
        if not isinstance(emoji, bool):
            raise ScutError(f"{path}: [mail] emoji must be true or false")
        mail = MailChannel(
            _string(table, "to", path, "mail"), _severity(table, path, "mail"), mail_format, emoji
        )
    webhooks = []
    for i, table in enumerate(_tables(raw.get("webhook", []), path, "webhook"), 1):
        where = f"webhook {i}"
        _known(table, {"url", "url_file", "format", "min_severity"}, path, where)
        url, url_from = _webhook_url(table, path, i)
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ScutError(f"{path}: [[webhook]] {i}: url must start with http:// or https://")
        fmt = table.get("format", "json")
        if fmt not in WEBHOOK_FORMATS:
            known = ", ".join(WEBHOOK_FORMATS)
            raise ScutError(f"{path}: [[webhook]] {i}: format {fmt!r} is not one of {known}")
        webhooks.append(WebhookChannel(url, fmt, _severity(table, path, where), url_from))
    commands = []
    for i, table in enumerate(_tables(raw.get("command", []), path, "command"), 1):
        where = f"command {i}"
        _known(table, {"argv", "min_severity"}, path, where)
        argv = table.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ScutError(
                f"{path}: [[command]] {i}: argv must be a non-empty list of strings "
                f"(it is run as is, never through a shell)"
            )
        commands.append(CommandChannel(argv, _severity(table, path, where)))
    slurm_mail = None
    if "slurm" in raw:
        table = _table(raw["slurm"], path, "slurm")
        # No mail_user: DelftBlue's sbatch rejects --mail-user outright, and
        # mails the user's own address anyway (#10, E3).
        _known(table, {"mail"}, path, "slurm")
        slurm_mail = table.get("mail")
        if slurm_mail not in SLURM_MAIL_TYPES:
            raise ScutError(f'{path}: [slurm] mail must be "failures" or "all", not {slurm_mail!r}')
    return AlertsConfig(desktop, mail, tuple(webhooks), tuple(commands), slurm_mail)


def _webhook_url(table: dict[str, Any], path: Path, i: int) -> tuple[str, Path]:
    """A webhook's URL, from ``url`` or from the file ``url_file`` names.

    -> the URL and the file it came from.  A relative ``url_file`` is relative
    to ``alerts.toml``'s directory, so ``"secrets/slack"`` works on every machine."""
    if ("url" in table) == ("url_file" in table):
        raise ScutError(f"{path}: [[webhook]] {i}: needs url or url_file, one of them")
    if "url" in table:
        return _string(table, "url", path, f"webhook {i}"), path
    name = _string(table, "url_file", path, f"webhook {i}")
    secret = path.parent / Path(name).expanduser()
    try:
        url = secret.read_text().strip()
    except OSError as e:
        raise ScutError(f"{path}: [[webhook]] {i}: cannot read url_file {secret}: {e}") from None
    if not url:
        raise ScutError(f"{path}: [[webhook]] {i}: url_file {secret} is empty")
    return url, secret


def _known(table: dict[str, Any], keys: set[str], path: Path, where: str) -> None:
    unknown = sorted(set(table) - keys)
    if unknown:
        place = f"[{where}]" if where else "the top level"
        raise ScutError(
            f"{path}: unknown key(s) {', '.join(unknown)} in {place}; "
            f"known: {', '.join(sorted(keys))}"
        )


def _table(value: object, path: Path, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ScutError(f"{path}: [{where}] must be a table")
    return value


def _tables(value: object, path: Path, where: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(t, dict) for t in value):
        raise ScutError(f"{path}: {where} must be written [[{where}]], a list of tables")
    return value


def _string(table: dict[str, Any], key: str, path: Path, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise ScutError(f'{path}: [{where}] needs {key} = "..."')
    return value


def _severity(table: dict[str, Any], path: Path, where: str) -> Severity:
    value = table.get("min_severity", DEFAULT_SEVERITY.label)
    if value not in [s.label for s in Severity]:
        raise ScutError(
            f"{path}: [{where}] min_severity {value!r} is not one of info, warning, error"
        )
    return Severity.from_label(value)


def channels(cfg: AlertsConfig) -> Iterator[tuple[str, Channel]]:
    """Every configured channel, with the name an alert's delivery record uses."""
    if cfg.desktop:
        yield "desktop", cfg.desktop
    if cfg.mail:
        yield "mail", cfg.mail
    for i, webhook in enumerate(cfg.webhooks, 1):
        yield f"webhook:{i}", webhook
    for i, command in enumerate(cfg.commands, 1):
        yield f"command:{i}", command


# --------------------------------------------------------------------------
# what a push says
# --------------------------------------------------------------------------


def body(alert: Alert) -> str:
    """A few plain lines: what, where, what the kind's detail says (its
    `lines`), and how to look and to clear it."""
    return "\n".join([_noticed(alert), *_facts(alert), _ack(alert)])


def html_body(alert: Alert) -> str:
    """The same as `body`, for a mail client that shows HTML.

    Inline styles only: mail clients drop ``<style>`` blocks and external sheets."""
    colour = SEVERITY_COLOUR[alert.severity.label]
    facts = "".join(f"<li>{escape(fact)}</li>" for fact in _facts(alert))
    return (
        '<html><body style="font-family: sans-serif">'
        f'<p style="border-left: 4px solid {colour}; padding-left: 8px">'
        f"<b>{escape(alert.subject)}</b><br>{escape(_noticed(alert))}</p>"
        f"<ul>{facts}</ul>"
        f"<p>To clear it: <code>{escape(_ack(alert))}</code></p>"
        "</body></html>\n"
    )


def _noticed(alert: Alert) -> str:
    return f"{alert.severity.label}: {alert.kind}, noticed {alert.at} on {alert.host}"


def _facts(alert: Alert) -> list[str]:
    lines = []
    if alert.campaign:
        lines.append(f"campaign: {alert.campaign.tasks_path}")
    return lines + alert.detail.lines()


def _ack(alert: Alert) -> str:
    return f"scut alerts ack {alert.id[:12]}"


def redact(url: str) -> str:
    """A webhook URL for a log line: the host, not the path (which is the secret)."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}/..."


# --------------------------------------------------------------------------
# running a channel's program; each channel's `send` raises DeliveryError on failure
# --------------------------------------------------------------------------


def _sendmail() -> str | None:
    return shutil.which("sendmail") or next(
        (p for p in SENDMAIL_PLACES if os.access(p, os.X_OK)), None
    )


def _run(argv: list[str], what: str, stdin: str = "") -> None:
    try:
        r = subprocess.run(
            argv, input=stdin, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, check=False
        )
    except FileNotFoundError:
        raise DeliveryError(f"{what}: {argv[0]} not found") from None
    except subprocess.TimeoutExpired:
        raise DeliveryError(f"{what}: no answer within {COMMAND_TIMEOUT} s") from None
    if r.returncode != 0:
        tail = r.stderr.strip().splitlines()[-1:] or [""]
        raise DeliveryError(f"{what}: exit {r.returncode} {tail[0]}".rstrip())


# --------------------------------------------------------------------------
# delivery
# --------------------------------------------------------------------------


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
    for name, channel in channels(cfg):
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


def advice(cfg: AlertsConfig) -> list[str]:
    """What `scut alerts test` says about the config besides whether each channel works."""
    from . import host

    notes = [
        f"{f} holds a webhook URL and can be read by others (mode "
        f"{f.stat().st_mode & 0o777:03o}); chmod 600 it"
        for f in exposures(cfg)
    ]
    if cfg.desktop and host.has_slurm():
        # Only here, not on every push: someone may forward notifications over
        # ssh on purpose, and one note when they test the setup is enough.
        notes.append(
            "[desktop] is set up on a machine with Slurm; a login node has no desktop "
            "session unless you forward one over ssh, so [mail] is the channel that works here"
        )
    return notes


def exposures(cfg: AlertsConfig) -> list[Path]:
    """Files holding a webhook URL that the group or others may read."""
    files = sorted({w.url_from for w in cfg.webhooks})
    return [f for f in files if f.exists() and f.stat().st_mode & 0o077]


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
    for name, channel in channels(cfg):
        try:
            channel.send(alert)
        except DeliveryError as e:
            out[name] = str(e)
        else:
            out[name] = "ok"
    return out
