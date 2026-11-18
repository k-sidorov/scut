"""The channels scut pushes to itself: desktop, mail, webhooks, a command.

Each channel's `send` raises `DeliveryError` on failure; `scut.alerts.delivery`
decides what to do about it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.header import Header
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

from scut.markup import Document
from scut.writers import Html, PlainText

from .kinds import Severity
from .messages import SEVERITY_COLOUR, SEVERITY_EMOJI, body, mail
from .record import Alert

WEBHOOK_TIMEOUT = 5  # seconds
COMMAND_TIMEOUT = 10  # seconds, also for `mail` and `notify-send`


WebhookFormat = Literal["ntfy", "json", "text"]
MailFormat = Literal["text", "html"]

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
    #: Whether the subject and the body start with the severity's emoji.  Off by
    #: default: some readers find them noise in a mailbox, or their client shows boxes.
    emoji: bool

    def subject(self, alert: Alert) -> str:
        if not self.emoji:
            return alert.subject
        return f"{SEVERITY_EMOJI[alert.severity.label]} {alert.subject}"

    def document(self, alert: Alert) -> Document:
        return mail(alert, emoji=self.emoji)

    def send(self, alert: Alert) -> None:
        if self.format == "html":
            self._send_html(alert)
            return
        mailer = shutil.which("mail")
        if mailer is None:
            raise DeliveryError("mail: no `mail` command on this machine")
        _run(
            [mailer, "-s", self.subject(alert), self.to], "mail", PlainText()(self.document(alert))
        )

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
        document = self.document(alert)
        msg.set_content(PlainText()(document))
        html = Html(accent=SEVERITY_COLOUR[alert.severity.label])
        msg.add_alternative(html(document), subtype="html")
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


Channel = DesktopChannel | MailChannel | WebhookChannel | CommandChannel


class DeliveryError(Exception):
    """One push that did not go through; the message says why, without secrets."""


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
