"""Pushing alerts: the per-user config, the channels, delivery and retry.

Nothing leaves the machine: webhooks go to an ``http.server`` on localhost in
a thread, commands are small Python scripts, and ``mail``/``notify-send`` are
faked through ``subprocess.run``.
"""

from __future__ import annotations

import dataclasses
import email
import email.policy
import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from email.header import decode_header
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_schedule import build_sleeper

from scut import alerts, cli, clock, host
from scut.alerts import channels, delivery, messages, settings
from scut.config import ScutError
from scut.model import HaltRecord
from scut.writers import Html, PlainText

#: The subject of a ``schedule.lost`` alert without a campaign or a schedule id.
LOST = "timed run lost, started and never recorded an end"


def write_config(text: str) -> Path:
    path = settings.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def recorder(out: Path, *, fail_unless: Path | None = None) -> str:
    """A [[command]] argv (as TOML) that appends its stdin, one JSON record, to
    `out` as one line; with `fail_unless`, it fails until that file exists."""
    script = (
        "import sys, pathlib\n"
        f"gate = {str(fail_unless) if fail_unless else ''!r}\n"
        "if gate and not pathlib.Path(gate).exists():\n"
        "    sys.exit('not yet')\n"
        f"with open({str(out)!r}, 'a') as f:\n"
        "    f.write(sys.stdin.read() + '\\n')\n"
    )
    return json.dumps([sys.executable, "-c", script])  # a JSON string list is a TOML array


def pushed(out: Path) -> list[dict]:
    return [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []


# --------------------------------------------------------------------------
# the config
# --------------------------------------------------------------------------


def test_no_config_file_means_no_push():
    assert settings.load() is None
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert not a.delivered


def test_a_full_config_is_read_with_defaults():
    write_config(
        """
[desktop]
[mail]
to = "me@example.org"
min_severity = "error"
[[webhook]]
url = "https://ntfy.sh/topic"
format = "ntfy"
[[webhook]]
url = "http://localhost:1/x"
[[command]]
argv = ["/bin/true"]
min_severity = "info"
"""
    )
    cfg = settings.load()
    assert cfg is not None
    assert [name for name, _ in settings.channels(cfg)] == [
        "desktop",
        "mail",
        "webhook:1",
        "webhook:2",
        "command:1",
    ]
    assert cfg.desktop is not None
    assert cfg.desktop.min_severity == alerts.Severity.WARNING
    assert cfg.webhooks[1].format == "json"
    assert cfg.commands[0].min_severity == alerts.Severity.INFO


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ("[pager]\n", "unknown key(s) pager in the top level"),
        ('[[webhook]]\nurl = "https://x/y"\ncolour = 1\n', "unknown key(s) colour in [webhook 1]"),
        ('[desktop]\nmin_severity = "loud"\n', "min_severity 'loud' is not one of"),
        ("[[command]]\nargv = []\n", "argv must be a non-empty list"),
        ('[[command]]\nargv = "notify me"\n', "argv must be a non-empty list"),
        ('[[webhook]]\nurl = "file:///etc/passwd"\n', "must start with http"),
        ('[[webhook]]\nurl = "https://x/y"\nformat = "xml"\n', "format 'xml' is not one of"),
        ("[mail]\n", 'needs to = "..."'),
        ('[mail]\nto = "a"\nmail_user = "b"\n', "unknown key(s) mail_user"),
        ('[webhook]\nurl = "https://x/y"\n', "must be written [[webhook]]"),
        ("[desktop\n", "not valid TOML"),
    ],
)
def test_a_bad_config_names_the_file_and_the_key(text, complaint):
    path = write_config(text)
    with pytest.raises(ScutError) as e:
        settings.load()
    assert str(path) in str(e.value)
    assert complaint in str(e.value)


def test_a_webhook_url_can_be_kept_in_a_file_beside_the_config():
    path = write_config('[[webhook]]\nurl_file = "secrets/hook"\n')
    secret = path.parent / "secrets" / "hook"
    secret.parent.mkdir()
    secret.write_text("https://hooks.example.org/T0/B0/xyz\n")
    secret.chmod(0o600)
    path.chmod(0o644)  # no secret in it, so readable is fine
    cfg = settings.load()
    assert cfg is not None
    assert cfg.webhooks[0].url == "https://hooks.example.org/T0/B0/xyz"
    assert settings.exposures(cfg) == []


def test_a_file_holding_a_url_that_others_can_read_is_named(tmp_path):
    path = write_config(
        f'[[webhook]]\nurl_file = "{tmp_path / "hook"}"\n[[webhook]]\nurl = "https://x/y"\n'
    )
    (tmp_path / "hook").write_text("https://x/z")
    (tmp_path / "hook").chmod(0o640)
    path.chmod(0o600)
    cfg = settings.load()
    assert cfg is not None
    assert settings.exposures(cfg) == [tmp_path / "hook"]
    path.chmod(0o604)
    assert settings.exposures(cfg) == sorted([tmp_path / "hook", path])
    assert "chmod 600" in settings.advice(cfg)[0]


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        (
            '[[webhook]]\nurl = "https://x/y"\nurl_file = "f"\n',
            "needs url or url_file, one of them",
        ),
        ('[[webhook]]\nformat = "json"\n', "needs url or url_file, one of them"),
        ('[[webhook]]\nurl_file = "missing"\n', "cannot read url_file"),
        ('[mail]\nto = "a"\nformat = "rtf"\n', "format 'rtf' is not one of text, html"),
        ('[mail]\nto = "a"\nemoji = "yes"\n', "emoji must be true or false"),
    ],
)
def test_bad_secrets_and_mail_options_are_refused(text, complaint):
    write_config(text)
    with pytest.raises(ScutError, match=complaint):
        settings.load()


def test_a_bad_config_is_a_warning_and_the_alert_is_still_recorded(monkeypatch):
    write_config("[pager]\n")
    warnings: list[str] = []
    monkeypatch.setattr("scut.alerts.delivery.logger.warning", warnings.append)
    assert alerts.emit("schedule.lost", key="k") is not None
    assert any("alerts are not pushed" in w for w in warnings)


# --------------------------------------------------------------------------
# routing and the command channel
# --------------------------------------------------------------------------


def test_only_alerts_at_or_above_min_severity_are_pushed(tmp_path):
    out = tmp_path / "pushed.jsonl"
    write_config(f'[[command]]\nargv = {recorder(out)}\nmin_severity = "warning"\n')
    alerts.emit("campaign.finished", key="info")
    alerts.emit("schedule.missed", key="warning")
    alerts.emit("schedule.lost", key="error")
    assert [p["kind"] for p in pushed(out)] == ["schedule.missed", "schedule.lost"]
    record = pushed(out)[0]
    assert record["subject"] == "timed run missed, never started in time"
    [stored] = [a for a in alerts.load_all() if a.kind == "schedule.missed"]
    assert set(stored.delivered) == {"command:1"}


def test_a_slow_command_is_cut_off_at_its_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(channels, "COMMAND_TIMEOUT", 0.5)
    write_config(f'[[command]]\nargv = ["{sys.executable}", "-c", "import time; time.sleep(30)"]\n')
    t0 = time.monotonic()
    a = alerts.emit("schedule.lost", key="k")
    assert time.monotonic() - t0 < 5
    assert a is not None
    assert "no answer within" in a.failed_deliveries["command:1"].error


# --------------------------------------------------------------------------
# webhooks, against a local server
# --------------------------------------------------------------------------


class Received:
    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], bytes]] = []
        self.delay = 0.0
        self.status = 200


@pytest.fixture
def server() -> Iterator[tuple[str, Received]]:
    got = Received()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            data = self.rfile.read(int(self.headers["Content-Length"]))
            got.requests.append((self.path, dict(self.headers), data))
            time.sleep(got.delay)
            self.send_response(got.status)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", got
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_webhook_ntfy_sends_a_title_and_a_body(server):
    url, got = server
    write_config(f'[[webhook]]\nurl = "{url}/scut-topic"\nformat = "ntfy"\n')
    alerts.emit("schedule.lost", key="k")
    [(path, headers, data)] = got.requests
    assert path == "/scut-topic"
    assert headers["Title"] == LOST
    assert headers["Priority"] == "urgent"
    assert data.decode().startswith("error: schedule.lost")


def test_webhook_ntfy_encodes_a_non_ascii_title(server):
    url, got = server
    write_config(f'[[webhook]]\nurl = "{url}/t"\nformat = "ntfy"\n')
    alerts.emit("schedule.lost", key="k", detail=alerts.ScheduleEnded(id="Zürich"))
    [(_, headers, _)] = got.requests
    [(raw, charset)] = decode_header(headers["Title"])
    assert isinstance(raw, bytes)
    assert raw.decode(charset or "ascii") == f"Zürich: {LOST}"


def test_webhook_json_sends_the_record(server):
    url, got = server
    write_config(f'[[webhook]]\nurl = "{url}/hook"\nformat = "json"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    [(_, headers, data)] = got.requests
    assert headers["Content-Type"] == "application/json"
    assert json.loads(data)["id"] == a.id


def test_webhook_text_is_what_slack_and_mattermost_take(server):
    url, got = server
    write_config(f'[[webhook]]\nurl = "{url}/hook"\nformat = "text"\n')
    alerts.emit("schedule.lost", key="k")
    [(_, _, data)] = got.requests
    assert json.loads(data)["text"].startswith(f"{LOST}\nerror: schedule.lost")


def test_a_webhook_error_is_recorded_without_the_url(server):
    url, got = server
    got.status = 500
    write_config(f'[[webhook]]\nurl = "{url}/secret-topic"\nformat = "ntfy"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    error = a.failed_deliveries["webhook:1"].error
    assert "HTTP 500" in error
    assert "secret-topic" not in error


def test_a_slow_webhook_is_cut_off_at_its_timeout(server, monkeypatch):
    url, got = server
    got.delay = 3
    monkeypatch.setattr(channels, "WEBHOOK_TIMEOUT", 0.5)
    write_config(f'[[webhook]]\nurl = "{url}/t"\n')
    t0 = time.monotonic()
    a = alerts.emit("schedule.lost", key="k")
    assert time.monotonic() - t0 < 2.5
    assert a is not None
    assert "webhook:1" in a.failed_deliveries


# --------------------------------------------------------------------------
# mail and desktop, through a fake subprocess.run
# --------------------------------------------------------------------------


@pytest.fixture
def fake_run(monkeypatch):
    calls: list[tuple[list[str], str]] = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs.get("input", "")))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("scut.alerts.channels.subprocess.run", run)
    return calls


def test_mail_runs_mail_with_the_subject_and_the_body_on_stdin(monkeypatch, fake_run):
    monkeypatch.setattr("scut.alerts.channels.shutil.which", lambda _: "/bin/mail")
    write_config('[mail]\nto = "me@example.org"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    [(argv, stdin)] = fake_run
    assert argv == ["/bin/mail", "-s", LOST, "me@example.org"]
    assert f"scut alerts ack {a.id[:12]}" in stdin


def test_mail_without_a_mailer_is_a_failed_delivery(monkeypatch, fake_run):
    monkeypatch.setattr("scut.alerts.channels.shutil.which", lambda _: None)
    write_config('[mail]\nto = "me@example.org"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert "no `mail` command" in a.failed_deliveries["mail"].error
    assert fake_run == []


def test_desktop_runs_notify_send_with_an_urgency(monkeypatch, fake_run):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    write_config("[desktop]\n")
    alerts.emit("schedule.lost", key="k")
    [(argv, _)] = fake_run
    assert argv[:4] == ["notify-send", "--app-name=scut", "--urgency=critical", LOST]


def test_desktop_without_a_session_bus_is_a_failed_delivery(monkeypatch, fake_run):
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    write_config("[desktop]\n")
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert "no session bus" in a.failed_deliveries["desktop"].error
    assert fake_run == []


def test_desktop_on_a_slurm_host_is_pushed_to_as_configured(monkeypatch, fake_run):
    """Someone may forward notifications over ssh on purpose: no nagging when pushing."""
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/forwarded")
    write_config("[desktop]\n")
    warnings: list[str] = []
    monkeypatch.setattr("scut.alerts.delivery.logger.warning", warnings.append)
    alerts.emit("schedule.lost", key="k")
    alerts.retry_pushes()
    assert len(fake_run) == 1
    assert warnings == []


def test_alerts_test_mentions_desktop_on_a_slurm_host(monkeypatch, fake_run, capsys):
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/forwarded")
    write_config("[desktop]\n")
    assert cli.main(["alerts", "test", "--json"]) == 0
    [note] = json.loads(capsys.readouterr().out)["advice"]
    assert "forward one over ssh" in note


def test_mail_with_emoji_starts_the_subject_with_the_severity(monkeypatch, fake_run):
    monkeypatch.setattr("scut.alerts.channels.shutil.which", lambda _: "/bin/mail")
    write_config('[mail]\nto = "me@example.org"\nemoji = true\n')
    alerts.emit("schedule.lost", key="k")
    [(argv, _)] = fake_run
    assert argv[2] == f"\N{CROSS MARK} {LOST}"


def test_mail_as_html_goes_through_sendmail_with_a_plain_alternative(monkeypatch, fake_run):
    monkeypatch.setattr(
        "scut.alerts.channels.shutil.which",
        lambda name: "/usr/sbin/sendmail" if name == "sendmail" else None,
    )
    write_config('[mail]\nto = "me@example.org"\nformat = "html"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert "mail" in a.delivered
    [(argv, stdin)] = fake_run
    assert argv == ["/usr/sbin/sendmail", "-t", "-i"]
    msg = email.message_from_string(stdin, policy=email.policy.default)
    assert msg["To"] == "me@example.org"
    assert msg["Subject"] == LOST
    assert msg.get_content_type() == "multipart/alternative"
    plain, html = (part.get_content() for part in msg.iter_parts())
    assert f"scut alerts ack {a.id[:12]}" in plain
    assert f">scut alerts ack {a.id[:12]}</code>" in html


def test_mail_as_html_without_sendmail_says_to_use_text(monkeypatch, fake_run):
    monkeypatch.setattr("scut.alerts.channels.shutil.which", lambda _: None)
    monkeypatch.setattr("scut.alerts.channels.SENDMAIL_PLACES", ())
    write_config('[mail]\nto = "me@example.org"\nformat = "html"\n')
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert 'use format = "text"' in a.failed_deliveries["mail"].error
    assert fake_run == []


def test_html_mail_escapes_what_it_shows():
    a = alerts.Alert(
        id="0" * 64,
        key="k",
        kind="test",
        severity=alerts.Severity.INFO,
        at="2026-11-06T00:00:00+00:00",
        host="h",
        detail=alerts.UnknownDetail({"note": "<script>"}),
        unknown={"subject": "a & b"},
    )
    html = Html(accent="#000")(messages.mail(a))
    assert "&lt;script&gt;" in html
    assert "a &amp; b" in html
    assert "<script>" not in html


# --------------------------------------------------------------------------
# retrying
# --------------------------------------------------------------------------


def test_a_failed_push_is_retried_later_then_given_up(tmp_path):
    out, ready = tmp_path / "pushed.jsonl", tmp_path / "ready"
    write_config(f"[[command]]\nargv = {recorder(out, fail_unless=ready)}\n")
    a = alerts.emit("schedule.lost", key="k")
    assert a is not None
    assert a.failed_deliveries["command:1"].error.endswith("not yet")
    at = clock.now()

    ready.touch()
    alerts.retry_pushes(at + timedelta(minutes=1))
    assert pushed(out) == [], "retried before RETRY_EVERY had passed"
    alerts.retry_pushes(at + timedelta(minutes=6))
    assert len(pushed(out)) == 1
    [stored] = alerts.load_all()
    assert "command:1" in stored.delivered
    assert not stored.failed_deliveries
    alerts.retry_pushes(at + timedelta(minutes=20))
    assert len(pushed(out)) == 1, "a delivered alert was pushed again"


def test_after_a_day_retrying_stops_and_the_record_says_so(tmp_path):
    out, ready = tmp_path / "pushed.jsonl", tmp_path / "ready"
    write_config(f"[[command]]\nargv = {recorder(out, fail_unless=ready)}\n")
    alerts.emit("schedule.lost", key="k")
    ready.touch()
    later = clock.now() + delivery.GIVE_UP_AFTER + timedelta(minutes=1)
    alerts.retry_pushes(later)
    alerts.retry_pushes(later + timedelta(hours=1))
    assert pushed(out) == []
    [stored] = alerts.load_all()
    assert stored.failed_deliveries["command:1"].gave_up is True


def test_a_later_command_retries_through_the_banner(tmp_path, monkeypatch):
    out, ready = tmp_path / "pushed.jsonl", tmp_path / "ready"
    write_config(f"[[command]]\nargv = {recorder(out, fail_unless=ready)}\n")
    alerts.emit("schedule.lost", key="k")
    ready.touch()
    monkeypatch.setattr(delivery, "RETRY_EVERY", timedelta(0))
    tasks = build_sleeper(tmp_path)
    assert cli.main(["status", str(tasks)]) == 0
    assert len(pushed(out)) == 1


def test_an_acknowledged_alert_is_not_retried(tmp_path, monkeypatch):
    out, ready = tmp_path / "pushed.jsonl", tmp_path / "ready"
    write_config(f"[[command]]\nargv = {recorder(out, fail_unless=ready)}\n")
    alerts.emit("schedule.lost", key="k")
    alerts.ack([], every=True)
    ready.touch()
    monkeypatch.setattr(delivery, "RETRY_EVERY", timedelta(0))
    alerts.retry_pushes()
    assert pushed(out) == []


# --------------------------------------------------------------------------
# scut alerts test
# --------------------------------------------------------------------------


def test_alerts_test_without_a_config_says_where_to_write_one(capsys):
    assert cli.main(["alerts", "test", "--json"]) == 1
    assert "alerts.toml" in json.loads(capsys.readouterr().out)["error"]


def test_alerts_test_pushes_to_every_channel_and_records_nothing(tmp_path, capsys):
    out = tmp_path / "pushed.jsonl"
    write_config(
        f'[[command]]\nargv = {recorder(out)}\nmin_severity = "error"\n'
        f'[[command]]\nargv = ["{sys.executable}", "-c", "raise SystemExit(3)"]\n'
    )
    assert cli.main(["alerts", "test", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)["channels"]
    assert result["command:1"] == "ok"
    assert result["command:2"].startswith(f"command {sys.executable}: exit 3")
    assert pushed(out)[0]["kind"] == "test"
    assert alerts.load_all() == []


# --------------------------------------------------------------------------
# muting a campaign
# --------------------------------------------------------------------------


def test_a_muted_campaign_records_its_alerts_and_pushes_none(tmp_path):
    out = tmp_path / "pushed.jsonl"
    write_config(f'[[command]]\nargv = {recorder(out)}\nmin_severity = "info"\n')
    tasks = build_sleeper(tmp_path)
    assert alerts.mute(tasks)
    a = alerts.campaign_halted(tasks, _halt_record())
    assert a is not None
    assert a.muted
    assert not a.delivered
    alerts.retry_pushes()  # a later command does not push it either
    assert pushed(out) == []
    [stored] = alerts.load_all()
    assert stored.muted


def test_unmuting_pushes_what_comes_next_not_what_was_muted(tmp_path):
    out = tmp_path / "pushed.jsonl"
    write_config(f"[[command]]\nargv = {recorder(out)}\n")
    tasks = build_sleeper(tmp_path)
    alerts.mute(tasks)
    alerts.campaign_halted(tasks, _halt_record("2026-11-06T10:00:00+01:00"))
    assert alerts.unmute(tasks)
    assert not alerts.unmute(tasks), "unmuting twice is not a change"
    alerts.retry_pushes()
    assert pushed(out) == []
    alerts.campaign_halted(tasks, _halt_record("2026-11-06T11:00:00+01:00"))
    [record] = pushed(out)
    assert record["detail"]["at"] == "2026-11-06T11:00:00+01:00"


def test_a_muted_local_run_pushes_nothing_and_the_banner_is_quiet(tmp_path, capsys):
    out = tmp_path / "pushed.jsonl"
    write_config(f'[[command]]\nargv = {recorder(out)}\nmin_severity = "info"\n')
    tasks = build_sleeper(tmp_path, seconds=0.1)
    assert cli.main(["alerts", "mute", str(tasks)]) == 0
    capsys.readouterr()
    assert cli.main(["submit", "--local", str(tasks), "--jobs", "4"]) != 0  # one arm fails
    err = capsys.readouterr().err
    assert "this campaign is muted" in err, "a muted submission says so"
    [a] = alerts.load_all()
    assert (a.kind, a.muted) == ("campaign.finished", True)
    assert "unacknowledged" not in err
    assert pushed(out) == []
    assert cli.main(["alerts"]) == 0
    assert "(muted)" in capsys.readouterr().out, "`scut alerts` still lists it"


def test_alerts_mute_and_unmute_from_the_command_line(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    assert cli.main(["alerts", "mute", str(tasks), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "campaign": str(tasks.resolve().parent),
        "muted": True,
        "changed": True,
    }
    assert (tasks.parent / alerts.MUTE_FILE).exists()
    assert cli.main(["status", str(tasks), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["muted"] is True
    assert cli.main(["status", str(tasks)]) == 0
    assert "alerts are muted" in capsys.readouterr().out
    assert cli.main(["alerts", "mute", str(tasks)]) == 0
    assert "already was" in capsys.readouterr().out
    assert cli.main(["alerts", "unmute", str(tasks)]) == 0
    assert "is unmuted" in capsys.readouterr().out
    assert not alerts.is_muted(tasks)
    assert cli.main(["alerts", "mute", str(tmp_path / "nope.json"), "--json"]) == 1


def _halt_record(at: str = "2026-11-06T10:00:00+01:00") -> HaltRecord:
    return HaltRecord.from_json(
        {
            "at": at,
            "node": "cmp1",
            "task": "a",
            "run_dir": "/runs/a",
            "when": "start",
            "changed": [{"dependency": "solver", "path": "/s", "expected": "e", "found": None}],
        }
    )


# --------------------------------------------------------------------------
# what a push says
# --------------------------------------------------------------------------


def _array_alert(**detail) -> alerts.Alert:
    return alerts.Alert(
        id="2d59a8c30e67" + "0" * 52,
        key="k",
        kind="array.finished",
        severity=alerts.Severity.WARNING,
        at="2026-11-11T08:07:58+01:00",
        host="cmp230",
        detail=alerts.ArrayFinished(
            array_job_id="900",
            tasks=2,
            failed=2,
            total=4,
            span=(1, 2),
            failed_by_host={"cmp299": 2},
            failed_run_dirs=["/runs/a", "/runs/b"],
            **detail,
        ),
        campaign=alerts.CampaignRef("/x/3/tasks.json", "lift", "3"),
    )


def test_an_array_finished_body_lists_failures_per_node_and_the_runs():
    lines = messages.body(_array_alert()).splitlines()
    assert lines[1:8] == [
        "campaign: /x/3/tasks.json",
        "array job: 900, 2 tasks",
        "failed, per node:",
        "  cmp299: 2",
        "failed runs:",
        "  /runs/a",
        "  /runs/b",
    ]


def test_an_array_finished_mail_tabulates_the_nodes_and_the_failed_runs():
    a = _array_alert(
        failed_runs=[
            alerts.FailedRun(1, "p", {"x": "y", "big": True}, "/in/a"),
            alerts.FailedRun(2, "p", {"x": 10}, "/in/b"),
        ]
    )
    assert PlainText()(messages.mail(a, emoji=True)) == (
        "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} Warning about your campaign "
        "`/x/3/tasks.json` after finishing Slurm array 900 (2 tasks)\n"
        "\n"
        "Failures per node:\n"
        "\n"
        "- Node: `cmp299`, number of failures: 2\n"
        "\n"
        "Failed runs:\n"
        "\n"
        "- Factor `x`: `y`, factor `big`: `true`, input: `/in/a`\n"
        "- Factor `x`: `10`, input: `/in/b`\n"
        "\n"
        "To investigate the failures, run `scut status /x/3/tasks.json`.\n"
        "\n"
        "This alert was issued on Nov 11, 2026 at 08:07:58 (UTC+01) on `cmp230`. "
        "To acknowledge it, run `scut alerts ack 2d59a8c30e67`.\n"
    )
    html = Html(accent="#ed6c02")(messages.mail(a))
    assert "<th" in html
    assert html.count("#ed6c02") == 1, "the lead's bar, and nothing else"
    assert html.count("<strong>") == 1
    assert "<strong>Warning about your campaign</strong> <code" in html
    assert ">/in/b</code></td>" in html


def test_an_array_finished_mail_from_an_older_record_lists_the_run_dirs():
    """Records before `failed_runs` have only the run dirs; a retry still shows them."""
    plain = PlainText()(messages.mail(_array_alert()))
    assert "- Run directory: `/runs/a`\n- Run directory: `/runs/b`\n" in plain
    assert "These are the first" not in plain
    many = _array_alert()
    assert isinstance(many.detail, alerts.ArrayFinished)
    many = dataclasses.replace(many, detail=dataclasses.replace(many.detail, failed=25))
    assert "These are the first 2 of 25 failed runs." in PlainText()(messages.mail(many))


@pytest.mark.parametrize(
    ("stamp", "shown"),
    [
        ("2026-11-11T08:07:58+01:00", "Nov 11, 2026 at 08:07:58 (UTC+01)"),
        ("2026-01-02T23:00:00+00:00", "Jan 2, 2026 at 23:00:00 (UTC)"),
        ("2026-07-02T09:30:00+05:30", "Jul 2, 2026 at 09:30:00 (UTC+05:30)"),
        ("2026-07-02T09:30:00-03:00", "Jul 2, 2026 at 09:30:00 (UTC-03)"),
    ],
)
def test_a_mail_says_when_in_words_with_the_offset_of_the_machine(stamp, shown):
    assert clock.in_words(datetime.fromisoformat(stamp)) == shown


def test_the_detail_of_a_kind_this_scut_does_not_know_is_shown_field_by_field():
    """A newer scut's alert, retried by this one, still says what it recorded."""
    record = {
        "id": "0" * 64,
        "key": "k",
        "kind": "campaign.exploded",
        "severity": "error",
        "at": "2026-11-06T10:00:00+01:00",
        "host": "h",
        "subject": "lift#3: exploded",
        "detail": {"where": "cmp1", "pieces": [1, 2]},
    }
    a = alerts.Alert.from_json(record)
    assert a.subject == "lift#3: exploded"
    assert messages.body(a).splitlines()[1:3] == ['where: "cmp1"', "pieces: [1, 2]"]
    assert a.to_json() == record
