"""Pushing alerts: the per-user config, ``alerts.toml``.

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
emoji = false                     # true starts the subject and the body with ✅, ⚠️ or ❌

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
included (`scut.alerts.mute`); this file is for what reaches you at all.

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
can, so keeping it out is the harness's job (see `scut.agents.manual`).
"""

from __future__ import annotations

import os
import tomllib
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from scut.config import ScutError

from .channels import (
    Channel,
    CommandChannel,
    DesktopChannel,
    MailChannel,
    WebhookChannel,
)
from .kinds import Severity

DEFAULT_SEVERITY = Severity.WARNING
WEBHOOK_FORMATS = ("ntfy", "json", "text")
MAIL_FORMATS = ("text", "html")
#: ``[slurm] mail`` -> sbatch's ``--mail-type``.  Slurm sends one summary mail per
#: array either way, not one per task, also for END,FAIL on a mixed array (#10, E1).
SLURM_MAIL_TYPES = {"failures": "FAIL", "all": "END,FAIL"}


SlurmMailMode = Literal["failures", "all"]


@dataclass(frozen=True, slots=True)
class AlertsConfig:
    """``~/.config/scut/alerts.toml``, validated (see `load`)."""

    desktop: DesktopChannel | None
    mail: MailChannel | None
    webhooks: tuple[WebhookChannel, ...]
    commands: tuple[CommandChannel, ...]
    #: ``[slurm] mail``: Slurm's own job mail on the work arrays, or None for none.
    slurm_mail: SlurmMailMode | None = None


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


def advice(cfg: AlertsConfig) -> list[str]:
    """What `scut alerts test` says about the config besides whether each channel works."""
    from scut import host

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
