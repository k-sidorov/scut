"""The alert store: one file per alert, emitted once, acknowledged, pruned."""

from __future__ import annotations

import dataclasses
import json
import multiprocessing
import re
from datetime import timedelta
from pathlib import Path

import pytest
from test_schedule import FakeSystemd, build_sleeper

from scut import alerts, cli, clock, systemd
from scut.agents import manual as agent_help
from scut.alerts import Alert, CampaignRef, ScheduleEnded, Severity, messages
from scut.config import Refusal
from scut.markup import Paragraph
from scut.submit import local, outcome, slurm
from scut.wrap import OUTCOME_FILE
from scut.writers import Html, PlainText

LIFT = CampaignRef(tasks_path="/x/3/tasks.json", experiment_name="lift", version="3")


def _emit(key: str = "k", kind: str = "campaign.finished"):
    return alerts.emit(kind, key=key)


def _emit_new(*keys: str) -> list[Alert]:
    out = [_emit(key) for key in keys]
    assert None not in out, "an alert was not created"
    return [a for a in out if a is not None]


def test_store_follows_xdg_state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert alerts.store_dir() == tmp_path / "scut" / "alerts"


def test_emitting_a_key_twice_gives_one_alert():
    first = _emit()
    assert first is not None
    assert first.id == alerts.alert_id("k")
    assert first.severity == Severity.INFO
    assert _emit() is None
    assert [a.id for a in alerts.load_all()] == [first.id]
    assert not list(alerts.store_dir().glob(".*.tmp")), "a temporary file was left behind"


def _emit_in_child(state_home: str, barrier) -> bool:  # pragma: no cover -- runs in a child
    import os

    os.environ["XDG_STATE_HOME"] = state_home
    barrier.wait()
    return alerts.emit("campaign.finished", key="race") is not None


def test_two_processes_emitting_at_once_converge_on_one_alert(tmp_path, monkeypatch):
    """The point of link-not-rename: exactly one emitter creates the alert."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    ctx = multiprocessing.get_context("spawn")
    n = 4
    with ctx.Manager() as manager:
        barrier = manager.Barrier(n)
        with ctx.Pool(n) as pool:
            created = pool.starmap(_emit_in_child, [(str(tmp_path), barrier)] * n)
    assert sorted(created) == [False] * (n - 1) + [True]
    assert len(list(alerts.store_dir().glob("*.json"))) == 1


def test_an_existing_alert_is_never_overwritten():
    [first] = _emit_new("k")
    alerts.ack([first.id])
    _emit()
    [stored] = alerts.load_all()
    assert stored.acked_at, "a second emit undid the acknowledgement"


def test_an_unknown_kind_is_a_programming_error():
    with pytest.raises(ValueError, match="CATALOGUE"):
        alerts.emit("campaign.exploded", key="x")


def test_a_kind_takes_only_its_own_detail_type():
    with pytest.raises(TypeError, match=re.escape("campaign.finished takes a CampaignFinished")):
        alerts.emit("campaign.finished", key="x", detail=ScheduleEnded(id="s"))


def test_an_unwritable_store_is_a_warning_not_an_error(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
    assert _emit() is None


def _alert(kind: str, detail: dict, campaign: CampaignRef | None = LIFT) -> Alert:
    return Alert(
        id="0" * 64,
        key="k",
        kind=kind,
        severity=alerts.CATALOGUE[kind].severity,
        at="2026-10-30T12:00:00+01:00",
        host="h",
        detail=alerts.CATALOGUE[kind].parse(detail),
        campaign=campaign,
    )


def test_subject_names_the_campaign_and_stays_one_short_line():
    assert _alert("schedule.missed", {}).subject == (
        "lift#3: timed run missed, never started in time"
    )
    long = _alert("schedule.failed", {"error": "a\nb " + "x" * 200}).subject
    assert "\n" not in long
    assert len(long) == alerts.SUBJECT_MAX


@pytest.mark.parametrize("kind", alerts.CATALOGUE)
def test_every_kind_renders_a_subject_even_from_an_empty_detail(kind):
    """An older scut's detail may lack fields a newer renderer reads."""
    assert _alert(kind, {}).subject.startswith("lift#3: ")


@pytest.mark.parametrize("campaign", [LIFT, None])
@pytest.mark.parametrize("kind", alerts.CATALOGUE)
def test_every_kind_renders_a_mail_even_from_an_empty_detail(kind, campaign):
    """A mail is rendered by whichever scut retries the push, from any scut's record."""
    document = messages.mail(_alert(kind, {}, campaign))
    assert PlainText()(document).count("scut alerts ack 000000000000") == 1
    lead = document.blocks[0]
    assert isinstance(lead, Paragraph)
    assert lead.accent, "the lead is set apart"
    assert ("tasks.json" in PlainText().block(lead)) == (campaign is not None)
    assert "<html>" in Html(accent="#000")(document)


def test_a_halt_mail_says_where_it_was_found_and_tabulates_what_changed():
    halt = {
        "at": "2026-11-06T10:00:00+01:00",
        "node": "cmp1",
        "task": "a",
        "run_dir": "/runs/a",
        "when": "start",
        "changed": [{"dependency": "solver", "path": "/s", "expected": "e" * 64, "found": None}],
    }
    plain = PlainText()(messages.mail(_alert("schedule.halted", {"id": "s1", "halt": halt})))
    assert plain.startswith(
        "Error about your campaign `/x/3/tasks.json` after the timed run `s1` was halted: "
        "solver changed\n"
    )
    assert (
        "Node `cmp1` found it before running task `a`, on Nov 6, 2026 at 10:00:00 (UTC+01)."
        in plain
    )
    assert (
        f"- Dependency: `solver`, path: `/s`, expected sha256: `{'e' * 12}`, found: nothing there"
        in plain
    )


@pytest.mark.parametrize(
    ("kind", "detail"),
    [
        (
            "campaign.started",
            {"array_job_id": "900", "position": 3, "total": 4, "host": "cmp1"},
        ),
        ("campaign.finished", {"counts": {"done": 3}, "tasks": 3, "not_produced": 0}),
        (
            "array.finished",
            {
                "array_job_id": "900",
                "tasks": 2,
                "failed": 1,
                "total": 4,
                "span": [1, 2],
                "failed_by_host": {"cmp1": 1},
                "failed_run_dirs": ["/runs/a"],
                "failed_runs": [
                    {"position": 1, "program": "p", "factors": {"x": 1}, "input": "/in/a"}
                ],
                "look": "scut status x",
            },
        ),
        (
            "campaign.halted",
            {
                "at": "2026-11-06T10:00:00+01:00",
                "node": "cmp1",
                "task": "a",
                "run_dir": "/runs/a",
                "when": "start",
                "changed": [{"dependency": "solver", "path": "/s", "expected": "e", "found": None}],
            },
        ),
        ("schedule.failed", {"id": "s", "outcome": "failed", "ran": 2, "failed": 1}),
        ("campaign.halted", {"not": "a halt record"}),
    ],
)
def test_each_kind_reads_back_its_detail_with_fields_it_does_not_know(kind, detail):
    """The stored ``detail`` is a contract for agents: it reads back as written."""
    record = {**detail, "from_a_newer_scut": 1}
    parsed = alerts.CATALOGUE[kind].parse(record)
    assert parsed.to_json() == record
    assert parsed.what()


def test_severities_compare_like_log_levels():
    assert Severity.INFO < Severity.WARNING < Severity.ERROR
    assert [Severity.from_label(s.label) for s in Severity] == list(Severity)


def test_a_record_round_trips_and_keeps_fields_this_scut_does_not_know():
    """Acknowledging an alert a newer scut wrote must not drop its new fields."""
    record = _alert("schedule.lost", {"id": "s"}).to_json()
    record["pushed_at"] = "2026-10-30T13:00:00+01:00"
    alert = Alert.from_json(record)
    assert alert.to_json() == record
    assert alert.campaign == LIFT


def test_an_alert_of_a_kind_this_scut_does_not_know_keeps_its_stored_subject():
    record = {**_alert("schedule.lost", {}).to_json(), "kind": "campaign.exploded"}
    record["subject"] = "lift#3: exploded"
    assert Alert.from_json(record).subject == "lift#3: exploded"


def test_ack_by_prefix_and_all():
    a, b, c = _emit_new("a", "b", "c")
    assert [x.id for x in alerts.ack([a.id[:8]])] == [a.id]
    assert {x.id for x in alerts.unacknowledged()} == {b.id, c.id}
    assert {x.id for x in alerts.ack([], every=True)} == {b.id, c.id}
    assert alerts.unacknowledged() == []


def test_ack_refuses_an_unknown_or_ambiguous_id_and_writes_nothing():
    a, _ = _emit_new("a", "b")
    with pytest.raises(Refusal, match="matches 0 alerts"):
        alerts.ack([a.id, "nope"])
    with pytest.raises(Refusal, match="matches 2 alerts"):
        alerts.ack([""])
    assert len(alerts.unacknowledged()) == 2


def test_prune_removes_only_old_acknowledged_alerts():
    old, recent, open_ = _emit_new("old", "recent", "open")
    alerts.ack([old.id, recent.id])
    now = clock.now()
    alerts.rewrite(
        dataclasses.replace(old, acked_at=clock.iso(now - alerts.PRUNE_AFTER - timedelta(days=1)))
    )
    assert alerts.prune(now) == 1
    assert {a.id for a in alerts.load_all()} == {recent.id, open_.id}


def test_agent_help_tabulates_the_catalogue_exactly():
    """The manual is static, so that its hash means something; its table of
    kinds must still say what `CATALOGUE` says, row for row."""
    row = re.compile(r"^\| `([a-z]+\.[a-z]+)` +\| (.+?) +\| (.+?) +\|$", re.MULTILINE)
    table = {kind: (severity, means) for kind, severity, means in row.findall(agent_help.text())}
    assert list(table) == list(alerts.CATALOGUE), "the alerts chapter's kinds, in catalogue order"
    for name, kind in alerts.CATALOGUE.items():
        severity, means = table[name]
        assert severity.startswith(f"`{kind.severity.label}`"), name
        assert means == kind.means, name


def test_scut_alerts_kinds_prints_the_catalogue(capsys):
    assert cli.main(["alerts", "kinds", "--json"]) == 0
    kinds = json.loads(capsys.readouterr().out)["kinds"]
    assert [k["kind"] for k in kinds] == list(alerts.CATALOGUE)
    assert kinds[0] == {
        "kind": "campaign.started",
        "severity": "info",
        "means": alerts.CATALOGUE["campaign.started"].means,
    }
    assert cli.main(["alerts", "kinds"]) == 0
    assert "schedule.lost" in capsys.readouterr().out


def test_scut_alerts_show_gives_one_alert_with_its_meaning(capsys):
    a = alerts.emit(
        "schedule.missed", key="warn", detail=ScheduleEnded(id="missed-one"), campaign=LIFT
    )
    assert a is not None
    assert cli.main(["alerts", "show", a.id[:8], "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["alert"]
    assert shown["id"] == a.id
    assert shown["means"] == alerts.CATALOGUE["schedule.missed"].means
    assert shown["detail"] == {"id": "missed-one", "outcome": "missed"}
    alerts.ack([a.id])
    assert cli.main(["alerts", "show", a.id]) == 0
    out = capsys.readouterr().out
    assert "lift#3: timed run missed" in out
    assert "means: a timed local run started too late" in out
    assert "acknowledged" in out
    assert "campaign: /x/3/tasks.json" in out
    assert cli.main(["alerts", "show", "nope", "--json"]) == 1
    assert "matches 0 alerts" in json.loads(capsys.readouterr().out)["error"]


def test_an_unknown_kind_says_so_when_shown():
    record = {**_alert("schedule.lost", {}).to_json(), "kind": "campaign.exploded"}
    assert "newer scut" in Alert.from_json(record).means


# --------------------------------------------------------------------------
# who emits what
# --------------------------------------------------------------------------


def _kinds() -> list[tuple[str, str]]:
    return [(a.kind, a.severity.label) for a in alerts.load_all()]


def test_a_local_run_that_finishes_the_campaign_emits_campaign_finished(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, limit=2)
    assert _kinds() == [], "a campaign with pending tasks is not finished"
    local.run_local(tasks, jobs=2)
    [a] = alerts.load_all()
    assert (a.kind, a.severity) == ("campaign.finished", Severity.WARNING)  # b, arm y fails
    assert a.subject.endswith(": finished, 3 of 4 done, 1 failed")
    assert a.campaign is not None
    assert a.campaign.tasks_path == str(tasks)
    assert a.detail == alerts.CampaignFinished(counts={"done": 3, "failed": 1}, tasks=4)


def test_a_timed_local_run_emits_its_schedule_alert(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, jobs=4, schedule_id="scut-t-1")
    assert sorted(_kinds()) == [("campaign.finished", "warning"), ("schedule.failed", "error")]
    [failed] = [a for a in alerts.load_all() if a.kind == "schedule.failed"]
    assert failed.key == "schedule.failed:scut-t-1"
    assert "1 of 4 failed" in failed.subject


def test_a_missed_timed_run_emits_schedule_missed(tmp_path):
    tasks = build_sleeper(tmp_path)
    local.run_local(tasks, not_after=clock.now() - timedelta(seconds=1), schedule_id="scut-t-2")
    assert _kinds() == [("schedule.missed", "warning")]


def test_an_interrupted_timed_run_emits_schedule_interrupted(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=30)
    local.run_local(tasks, until=clock.now() + timedelta(seconds=1), schedule_id="scut-t-3")
    assert _kinds() == [("schedule.interrupted", "warning")]


def test_a_refused_timed_run_emits_schedule_failed_with_the_reason(tmp_path):
    tasks = build_sleeper(tmp_path)
    data = json.loads(tasks.read_text())
    data["wrapper_python"] = str(tmp_path / "gone" / "python3")
    tasks.write_text(json.dumps(data))
    with pytest.raises(Refusal):
        local.run_local(tasks, schedule_id="scut-t-4")
    [a] = alerts.load_all()
    assert a.kind == "schedule.failed"
    assert "refused to start" in a.subject
    assert isinstance(a.detail, ScheduleEnded)
    assert a.detail.error is not None
    assert "no longer exists" in a.detail.error


def test_an_untimed_local_run_emits_no_schedule_alert(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks, limit=1)
    assert _kinds() == []


def test_slurm_submit_emits_campaign_finished_once_reconcile_settles_the_last_task(tmp_path):
    """No Slurm is asked anything: with nothing pending, submit stops after reconcile
    (with no summary job to queue)."""
    tasks = build_sleeper(tmp_path, summary=False)
    data = json.loads(tasks.read_text())
    for i, t in enumerate(data["tasks"]):
        t["status"], t["slurm_job_id"] = "submitted", f"7_{i}"
    tasks.write_text(json.dumps(data))
    [first, *rest] = data["tasks"]
    for t in rest:
        Path(t["run_dir"]).mkdir(parents=True)
        (Path(t["run_dir"]) / OUTCOME_FILE).write_text(json.dumps({"exit_code": 0}))
    assert slurm.submit(tasks) == 0
    assert _kinds() == [], "one task is still submitted"
    Path(first["run_dir"]).mkdir(parents=True)
    (Path(first["run_dir"]) / OUTCOME_FILE).write_text(json.dumps({"exit_code": 0}))
    assert slurm.submit(tasks) == 0
    assert slurm.submit(tasks) == 0
    assert _kinds() == [("campaign.finished", "info")]


# --------------------------------------------------------------------------
# the banner and `scut alerts`
# --------------------------------------------------------------------------


def test_the_banner_is_on_stderr_and_json_stays_clean(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    alerts.emit("schedule.lost", key="lost", detail=ScheduleEnded(id="lost-one"))
    capsys.readouterr()
    assert cli.main(["status", str(tasks), "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["total"] == 4
    assert "1 unacknowledged alert(s)" in err
    assert "lost-one: timed run lost" in err
    assert "scut alerts" in err


def test_no_banner_with_help(capsys):
    alerts.emit("schedule.lost", key="lost", detail=ScheduleEnded(id="lost-one"))
    with pytest.raises(SystemExit):
        cli.main(["status", "--help"])
    assert "lost-one" not in capsys.readouterr().err


def test_warnings_stay_until_acked_and_info_is_shown_once(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    alerts.emit("schedule.done", key="info", detail=ScheduleEnded(id="all-done"))
    alerts.emit("schedule.missed", key="warn", detail=ScheduleEnded(id="missed-one"))
    capsys.readouterr()
    cli.main(["status", str(tasks)])
    err = capsys.readouterr().err
    assert "all-done" in err
    assert "missed-one" in err
    cli.main(["status", str(tasks)])
    err = capsys.readouterr().err
    assert "all-done" not in err
    assert "missed-one" in err
    assert cli.main(["alerts", "ack", "--all"]) == 0
    cli.main(["status", str(tasks)])
    assert "missed-one" not in capsys.readouterr().err


def test_the_banner_shows_the_newest_few(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    for i in range(5):
        alerts.emit("schedule.missed", key=str(i), detail=ScheduleEnded(id=f"missed-{i}"))
    capsys.readouterr()
    cli.main(["status", str(tasks)])
    err = capsys.readouterr().err
    assert "5 unacknowledged" in err
    assert "... and 2 older" in err


def test_scut_alerts_lists_and_acks(capsys):
    a = alerts.emit("schedule.missed", key="warn", detail=ScheduleEnded(id="missed-one"))
    assert a is not None
    capsys.readouterr()
    assert cli.main(["alerts", "--json"]) == 0
    [listed] = json.loads(capsys.readouterr().out)["alerts"]
    assert listed["id"] == a.id
    assert listed["severity"] == "warning"
    assert listed["subject"] == "missed-one: timed run missed, never started in time"
    assert cli.main(["alerts", "ack", a.id[:10], "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"acked": [a.id]}
    assert cli.main(["alerts", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"alerts": []}
    assert cli.main(["alerts", "--all"]) == 0
    assert "(acked)" in capsys.readouterr().out


def test_scut_alerts_ack_wants_ids_or_all(capsys):
    assert cli.main(["alerts", "ack", "--json"]) == 1
    assert "either alert IDs or --all" in json.loads(capsys.readouterr().out)["error"]


def test_a_broken_store_does_not_fail_the_command(tmp_path, monkeypatch, capsys):
    tasks = build_sleeper(tmp_path)
    monkeypatch.setattr(alerts, "banner", lambda: 1 / 0)
    assert cli.main(["status", str(tasks)]) == 0
    assert "could not check for alerts" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("recorded", "next_elapse", "kind"),
    [
        ({"outcome": "running"}, "", "schedule.lost"),  # started, then died
        (None, "", "schedule.missed"),  # the timer never fired
    ],
)
def test_the_banner_check_emits_what_nobody_recorded(
    tmp_path, monkeypatch, capsys, recorded, next_elapse, kind
):
    fake = FakeSystemd(next_elapse="Fri 2026-10-02 22:00:00 CEST")
    monkeypatch.setattr(systemd, "_run", fake)
    tasks = build_sleeper(tmp_path)
    info = systemd.install(
        systemd.plan(
            tasks,
            at=clock.now() + timedelta(hours=1),
            until=None,
            jobs=1,
            grace=timedelta(minutes=15),
            wake=False,
        )
    )
    if recorded:
        outcome.write(outcome.path(tasks, info["id"]), recorded)
    fake.next_elapse = next_elapse

    capsys.readouterr()
    cli.main(["status", str(tasks)])
    assert _kinds() == [], "a schedule not yet past its time was judged"

    monkeypatch.setattr(systemd, "OVERDUE_AFTER", timedelta(hours=-2))
    cli.main(["status", str(tasks)])
    [a] = alerts.load_all()
    assert a.kind == kind
    assert a.key == f"{kind}:{info['id']}"
    assert a.subject in capsys.readouterr().err

    outcome.write(outcome.path(tasks, info["id"]), {"outcome": "done"})
    calls = len(fake.calls)
    cli.main(["status", str(tasks)])
    assert len(fake.calls) == calls, "asked systemd about a schedule that has an outcome"


def test_a_schedule_whose_tasks_json_is_gone_is_named_by_its_id(tmp_path):
    a = alerts.schedule_ended(
        {"id": "scut-gone-v1-x", "outcome": "missed"}, tmp_path / "1" / "tasks.json"
    )
    assert a is not None
    assert a.subject.startswith("scut-gone-v1-x: timed run missed")
