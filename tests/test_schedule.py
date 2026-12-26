"""Local runs now and later: time parsing, unit files, state, and the runner.

Nothing here touches the real systemd: every ``systemctl``/``loginctl`` call
goes through ``systemd._run``, which these tests replace.  The real thing is
exercised by ``test_schedule_systemd.py``, opt-in.  The local runs below are
real, though, against the fixture program in ``tests/fixtures/sleeper``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scut import __version__, cli, clock, host, systemd
from scut.agents import manual as agent_help
from scut.alerts import settings
from scut.config import Refusal, ScutError
from scut.submit import common, local, outcome

SLEEPER = Path(__file__).parent / "fixtures" / "sleeper"
PARSER = Path(__file__).parent.parent / "src" / "scut" / "parsers" / "loguru_evt.py"
TZ = timezone(timedelta(hours=2))
BASE = datetime(2026, 10, 2, 20, 15, 0, tzinfo=TZ)


def build_sleeper(
    root: Path, seconds: float = 0.5, exp: str | None = None, *, summary: bool = True
) -> Path:
    """The sleeper campaign; with ``summary=False``, its config turns the summary
    job off (`test_toolchain.NO_SUMMARY`), for a test about something else."""
    exp = exp or f"t{uuid.uuid4().hex[:8]}"
    config = SLEEPER / "sweep.toml"
    if not summary:
        from test_toolchain import NO_SUMMARY

        root.mkdir(parents=True, exist_ok=True)
        copy = root / "sleeper-no-summary.toml"
        copy.write_text(config.read_text() + NO_SUMMARY)
        config = copy
    assert (
        cli.main(
            [
                "build",
                str(config),
                f"-Dhere={SLEEPER}",
                f"-Droot={root}",
                f"-Dexp={exp}",
                f"-Dseconds={seconds}",
                f"-Dparser={PARSER}",
            ]
        )
        == 0
    )
    return (root / "experiments" / "latest" / "tasks.json").resolve()


def tasks_of(path: Path) -> list[dict]:
    return json.loads(path.read_text())["tasks"]


def events_of(task: dict) -> list[dict]:
    files = sorted((Path(task["run_dir"]) / "events").glob("*.jsonl"))
    return [json.loads(line) for f in files for line in f.read_text().splitlines() if line]


# --------------------------------------------------------------------------
# times
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("+30s", BASE + timedelta(seconds=30)),
        ("+1h30m", BASE + timedelta(hours=1, minutes=30)),
        ("+1d", BASE + timedelta(days=1)),
        ("22:00", BASE.replace(hour=22, minute=0)),  # still ahead: today
        ("07:30", BASE.replace(hour=7, minute=30) + timedelta(days=1)),  # passed: tomorrow
        ("20:15", BASE + timedelta(days=1)),  # exactly now: tomorrow
        ("2026-10-03T01:00:00+02:00", datetime(2026, 10, 3, 1, 0, tzinfo=TZ)),
    ],
)
def test_parse_when(text, expected):
    assert clock.parse_when(text, base=BASE) == expected


def test_parse_when_naive_iso_is_local():
    assert clock.parse_when("2030-01-01T00:00").utcoffset() is not None


@pytest.mark.parametrize("bad", ["tomorrow", "+5x", "25:00", "+"])
def test_parse_when_refuses_nonsense(bad):
    with pytest.raises(Refusal):
        clock.parse_when(bad, base=BASE)


def test_parse_duration():
    assert clock.parse_duration("0s") == timedelta(0)
    assert clock.parse_duration("15m") == timedelta(minutes=15)
    with pytest.raises(Refusal):
        clock.parse_duration("15 minutes")


# --------------------------------------------------------------------------
# units
# --------------------------------------------------------------------------


def test_render_units():
    tasks = Path("/data/my exp/experiments/3/tasks.json")
    at = BASE.replace(hour=22, minute=0)
    argv = systemd.exec_argv(
        tasks,
        "scut-x-v3-20261002T220000",
        jobs=4,
        until=at + timedelta(hours=8),
        not_after=at + timedelta(minutes=15),
        python="/venv/bin/python",
    )
    service, timer = systemd.render_units(
        "scut-x-v3-20261002T220000",
        tasks,
        at=at,
        argv=argv,
        until=at + timedelta(hours=8),
        wake=True,
        cwd="/data/my exp",
        path_env="/venv/bin:/usr/bin:/odd%dir",
    )
    lines = service.splitlines()
    assert lines[0] == systemd.MARKER
    assert (
        "ExecStart=/venv/bin/python -m scut.cli submit --local "
        '"/data/my exp/experiments/3/tasks.json" --jobs 4 '
        "--schedule-id scut-x-v3-20261002T220000 "
        "--until 2026-10-03T06:00:00+02:00 "
        "--not-after 2026-10-02T22:15:00+02:00"
    ) in lines
    assert 'WorkingDirectory="/data/my exp"' in lines
    assert "Environment=PATH=/venv/bin:/usr/bin:/odd%%dir" in lines  # % escaped
    assert "X-ScutTasks=/data/my exp/experiments/3/tasks.json" in lines
    assert "X-ScutScheduledFor=2026-10-02T22:00:00+02:00" in lines
    assert "KillMode=mixed" in lines
    assert f"RuntimeMaxSec={8 * 3600 + 120}" in lines
    assert (
        "StandardOutput=append:/data/my exp/experiments/3/schedules/scut-x-v3-20261002T220000.log"
    ) in lines

    tl = timer.splitlines()
    assert "OnCalendar=2026-10-02 20:00:00 UTC" in tl  # DST-proof
    assert "Persistent=false" in tl  # missed = skipped
    assert "WakeSystem=true" in tl
    assert "Unit=scut-x-v3-20261002T220000.service" in tl
    assert "WantedBy=timers.target" in tl


def test_make_id_is_unit_name_safe():
    sid = systemd.make_id("my exp/1.2", Path("/e/7/tasks.json"), BASE)
    assert re.fullmatch(r"scut-my_exp_1_2-v7-[0-9a-f]{6}-20261002T201500", sid)


def test_make_id_differs_per_tasks_json():
    a = systemd.make_id("same", Path("/exp-a/1/tasks.json"), BASE)
    b = systemd.make_id("same", Path("/exp-b/1/tasks.json"), BASE)
    assert a != b


# --------------------------------------------------------------------------
# state, and talking to a fake systemd
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recorded", "service", "timer", "state"),
    [
        (None, {}, {"NextElapseUSecRealtime": "Fri 2026-10-02 22:00:00 CEST"}, "scheduled"),
        (None, {"ActiveState": "active"}, {}, "running"),
        ({"outcome": "running"}, {"ActiveState": "active"}, {}, "running"),
        ({"outcome": "running"}, {"ActiveState": "inactive"}, {}, "lost"),
        ({"outcome": "done"}, {"ActiveState": "inactive"}, {}, "done"),
        ({"outcome": "missed"}, {}, {}, "missed"),
        (None, {"ActiveState": "inactive"}, {"NextElapseUSecRealtime": ""}, "missed"),
    ],
)
def test_derive_state(recorded, service, timer, state):
    assert outcome.derive_state(recorded, service, timer) == state


def test_a_state_is_terminal_unless_scheduled_or_running():
    assert [s for s in outcome.State if not s.is_terminal] == [
        outcome.State.SCHEDULED,
        outcome.State.RUNNING,
    ]


def test_an_outcome_file_with_an_unknown_state_is_refused():
    with pytest.raises(ScutError, match="unknown schedule state 'exploded'"):
        outcome.derive_state({"outcome": "exploded"}, {}, {})


class FakeSystemd:
    """Records calls; answers ``show`` from a table; lingering configurable."""

    def __init__(self, linger="yes", next_elapse="Fri 2026-10-02 22:00:00 CEST"):
        self.calls, self.linger, self.next_elapse = [], linger, next_elapse
        self.active: set[str] = set()

    def __call__(self, argv):
        self.calls.append(argv)
        out = ""
        if argv[0] == "loginctl":
            out = self.linger + "\n"
        elif "show" in argv:
            unit = argv[3]
            if unit.endswith(".timer"):
                out = f"NextElapseUSecRealtime={self.next_elapse}\n"
            else:
                out = f"ActiveState={'active' if unit in self.active else 'inactive'}\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def fake_systemd(tmp_path, monkeypatch):
    fake = FakeSystemd()
    monkeypatch.setattr(systemd, "_run", fake)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return fake


def _plan(tasks, **kw):
    at = clock.now() + timedelta(hours=1)
    return systemd.plan(
        tasks, at=at, until=None, jobs=1, grace=timedelta(minutes=15), wake=False, **kw
    )


def test_install_list_cancel_roundtrip(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = systemd.install(_plan(tasks))
    assert (systemd.unit_dir() / f"{info['id']}.timer").exists()
    assert ["systemctl", "--user", "enable", "--now", f"{info['id']}.timer"] in fake_systemd.calls

    [s] = systemd.list_schedules()
    assert s["id"] == info["id"]
    assert s["state"] == "scheduled"
    assert s["tasks_path"] == str(tasks)
    assert s["counts"] == {"pending": 4}

    assert systemd.cancel([info["id"]])[0]["removed"]
    assert not list(systemd.unit_dir().glob("scut-*"))


def test_duplicate_schedule_is_refused(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = _plan(tasks)
    systemd.install(dict(info))
    with pytest.raises(Refusal, match="already exists"):
        systemd.install(dict(info))


def test_same_name_same_version_same_time_are_two_schedules(tmp_path, fake_systemd):
    # Sibling configs: same experiment_name, both version 1, same --at.
    a = build_sleeper(tmp_path / "a", exp="same-name")
    b = build_sleeper(tmp_path / "b", exp="same-name")
    assert a.parent.name == b.parent.name
    at = clock.now() + timedelta(hours=1)
    ia, ib = (
        systemd.install(
            systemd.plan(t, at=at, until=None, jobs=1, grace=timedelta(minutes=15), wake=False)
        )
        for t in (a, b)
    )
    assert ia["id"] != ib["id"]
    assert {s["tasks_path"] for s in systemd.list_schedules()} == {str(a), str(b)}


def test_id_held_by_another_tasks_json_names_it(tmp_path, fake_systemd):
    a = build_sleeper(tmp_path / "a", exp="same-name")
    b = build_sleeper(tmp_path / "b", exp="same-name")
    ia = systemd.install(_plan(a))
    ib = _plan(b)
    ib["id"] = ia["id"]  # force a collision
    with pytest.raises(Refusal, match=re.escape(str(a))) as e:
        systemd.install(ib)
    assert "already scheduled" not in (e.value.remedy or "")


def test_no_linger_is_refused_with_remedy(tmp_path, fake_systemd):
    fake_systemd.linger = "no"
    tasks = build_sleeper(tmp_path)
    with pytest.raises(Refusal) as e:
        systemd.install(_plan(tasks))
    assert "enable-linger" in (e.value.remedy or "")
    assert not list(systemd.unit_dir().glob("scut-*"))
    systemd.install(_plan(tasks), check_linger=False)  # explicit override works


def test_cancel_refuses_a_running_schedule_without_stop(tmp_path, fake_systemd):
    tasks = build_sleeper(tmp_path)
    info = systemd.install(_plan(tasks))
    fake_systemd.active.add(f"{info['id']}.service")
    with pytest.raises(Refusal) as e:
        systemd.cancel([info["id"]])
    assert "--stop" in (e.value.remedy or "")
    systemd.cancel([info["id"]], stop=True)
    assert ["systemctl", "--user", "stop", f"{info['id']}.service"] in fake_systemd.calls


def test_plan_refuses_the_past_and_an_inverted_window(tmp_path):
    tasks = build_sleeper(tmp_path)
    t = clock.now()
    with pytest.raises(Refusal, match="not in the future"):
        systemd.plan(tasks, at=t - timedelta(seconds=1), until=None, jobs=1, grace=None, wake=False)
    with pytest.raises(Refusal, match="not after"):
        systemd.plan(
            tasks,
            at=t + timedelta(hours=1),
            until=t + timedelta(minutes=5),
            jobs=1,
            grace=None,
            wake=False,
        )


def test_plan_targets_the_numbered_dir_not_latest(tmp_path):
    build_sleeper(tmp_path)
    info = _plan(tmp_path / "experiments" / "latest" / "tasks.json")
    assert "/latest/" not in info["tasks_path"]
    assert info["tasks_path"].endswith("/experiments/1/tasks.json")


def test_json_refusal_is_one_object_on_stdout(tmp_path, capsys):
    tasks = build_sleeper(tmp_path)
    capsys.readouterr()
    code = cli.main(["submit", "--local", str(tasks), "--json", "--at", "2000-01-01T00:00"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"error", "remedy"}
    assert "future" in out["error"]


def test_dry_run_json_changes_nothing(tmp_path, capsys, fake_systemd):
    tasks = build_sleeper(tmp_path)
    capsys.readouterr()
    assert (
        cli.main(
            [
                "submit",
                "--local",
                str(tasks),
                "--json",
                "--dry-run",
                "--at",
                "+1h",
                "--until",
                "+2h",
                "--jobs",
                "2",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"]
    assert "OnCalendar=" in out["units"]["timer"]
    at = datetime.fromisoformat(out["scheduled_for"])
    # --until counts from --at, not from now.
    assert datetime.fromisoformat(out["until"]) - at == timedelta(hours=2)
    assert out["exec_start"][-4:-2] == ["--until", out["until"]]
    assert fake_systemd.calls == []


@pytest.mark.parametrize(
    ("argv", "slurm_host", "named"),
    [
        (["submit", "--at", "+1h"], True, "--at"),  # --at without --local
        (["submit", "--nice", "10"], True, "--nice"),
        (["submit", "--nice", "0"], True, "--nice"),
        (["submit", "--jobs", "2"], True, "--jobs"),  # local-only flag for Slurm
        (["submit", "--local", "--wake"], False, "--wake"),  # --at-only flag without --at
    ],
)
def test_flag_combinations_are_refused(tmp_path, monkeypatch, capsys, argv, slurm_host, named):
    """On the host where the command itself is allowed, so the flags decide."""
    tasks = build_sleeper(tmp_path)
    monkeypatch.setattr(host, "has_slurm", lambda: slurm_host)
    assert cli.main([*argv, str(tasks)]) == 1
    assert named in capsys.readouterr().err


def _fake_topology(root: Path, siblings: dict[int, str]) -> Path:
    for cpu, listed in siblings.items():
        topo = root / f"cpu{cpu}" / "topology"
        topo.mkdir(parents=True)
        (topo / "thread_siblings_list").write_text(listed + "\n")
    return root


def test_physical_cores_counts_hyperthreads_once(tmp_path, monkeypatch):
    # Two cores with two threads each, numbered as Linux does on most x86.
    sysfs = _fake_topology(tmp_path, {0: "0,2", 1: "1,3", 2: "0,2", 3: "1,3"})
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3})
    assert host.physical_cores(sysfs) == 2
    # Pinned to one thread of each core (taskset): still two cores.
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1})
    assert host.physical_cores(sysfs) == 2
    # Pinned to both threads of one core: one.
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 2})
    assert host.physical_cores(sysfs) == 1


def test_physical_cores_unknown_without_topology(tmp_path):
    assert host.physical_cores(tmp_path / "nothing-here") is None


@pytest.mark.parametrize(("jobs", "warned"), [(4, True), (2, False)])
def test_jobs_above_physical_cores_warn(tmp_path, monkeypatch, capsys, fake_systemd, jobs, warned):
    """A warning, not a refusal: the run is still planned."""
    tasks = build_sleeper(tmp_path)
    monkeypatch.setattr(host, "physical_cores", lambda: 2)
    argv = ["submit", "--local", str(tasks), "--json", "--at", "+1h", "--dry-run"]
    assert cli.main([*argv, "--jobs", str(jobs)]) == 0
    err = capsys.readouterr().err
    assert ("more than the 2 physical cores" in err) == warned


# --------------------------------------------------------------------------
# the local runner, for real, against the fixture program
# --------------------------------------------------------------------------


def test_local_run_records_done_failed_and_timestamps(tmp_path, capsys):
    tasks = build_sleeper(tmp_path, seconds=0.2)
    capsys.readouterr()
    assert cli.main(["submit", "--local", str(tasks), "--json"]) == 1  # one cell fails
    out = json.loads(capsys.readouterr().out)  # child stdout kept off stdout
    assert "nice" not in out
    assert all("nice" not in task for task in tasks_of(tasks))
    assert out["outcome"] == "failed"
    assert (out["done"], out["failed"]) == (3, 1)
    by_id = {t["id"]: t for t in tasks_of(tasks)}
    assert by_id["sleep/arm=y/cases/b"]["status"] == "failed"
    assert all(t["started_at"] and t["finished_at"] for t in by_id.values())


@pytest.mark.parametrize("scheduled", [False, True])
def test_local_task_and_wrapper_use_requested_niceness(tmp_path, capsys, fake_systemd, scheduled):
    tasks = build_sleeper(tmp_path, summary=False)
    data = json.loads(tasks.read_text())
    data["tasks"] = data["tasks"][:1]
    data["tasks"][0]["command"] = [
        "python3",
        "-c",
        "import json, os; from pathlib import Path; "
        "(Path(os.environ['EXPERIMENT_RUN_DIR']) / 'priorities.json').write_text(json.dumps(["
        "os.getpriority(os.PRIO_PROCESS, pid) for pid in (os.getppid(), 0)]))",
    ]
    tasks.write_text(json.dumps(data))
    capsys.readouterr()
    argv = ["submit", "--local", str(tasks), "--nice", "10", "--json"]
    inherited = os.getpriority(os.PRIO_PROCESS, 0)
    expected = max(10, inherited)
    if scheduled:
        assert cli.main([*argv, "--at", "+1h"]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert cli.main(["schedule", "list"]) == 0
        assert "nice=10" in capsys.readouterr().out
        service = (systemd.unit_dir() / (plan["id"] + ".service")).read_text()
        command = next(
            line.removeprefix("ExecStart=")
            for line in service.splitlines()
            if line.startswith("ExecStart=")
        )
        subprocess.run(shlex.split(command), check=True)
        summary = json.loads(Path(plan["outcome_file"]).read_text())
    else:
        assert cli.main(argv) == 0
        summary = json.loads(capsys.readouterr().out)
    [task] = tasks_of(tasks)
    assert json.loads((Path(task["run_dir"]) / "priorities.json").read_text()) == [expected] * 2
    assert summary["nice"] == task["nice"] == expected
    assert os.getpriority(os.PRIO_PROCESS, 0) == inherited


@pytest.mark.parametrize("value", [-1, 0, 20])
def test_nice_refuses_before_running(tmp_path, capsys, value):
    assert cli.main(["submit", "--local", "--nice", str(value), "--json"]) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert "1..19" in refusal["error"]
    assert refusal["remedy"]


def test_jobs_run_in_parallel(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=2)
    t0 = time.monotonic()
    local.run_local(tasks, jobs=4)
    elapsed = time.monotonic() - t0
    assert elapsed < 5, f"4 x 2 s tasks with --jobs 4 took {elapsed:.1f} s: not parallel"


def test_until_cuts_off_tasks_back_to_pending(tmp_path):
    tasks = build_sleeper(tmp_path, seconds=30)
    code = local.run_local(tasks, jobs=2, until=clock.now() + timedelta(seconds=4))
    assert code == 0
    ts = tasks_of(tasks)
    assert [t["status"] for t in ts] == ["pending"] * 4
    cut = [t for t in ts if t.get("interrupted")]
    assert len(cut) == 2  # the two in flight; two never started
    assert_terminated_cleanly(cut)


def assert_terminated_cleanly(cut: list[dict]) -> None:
    """Invariant 4 through the local runner: a program that got going logged
    that it was terminated.  (One signalled before its handler was even
    installed has nothing to keep, and is still back in ``pending``.)"""
    started = [t for t in cut if any(e.get("type") == "start" for e in events_of(t))]
    assert started, "no cut-off task had even started; the deadline was too tight"
    for t in started:
        assert any(e.get("type") == "terminated" for e in events_of(t)), t["id"]


def test_not_after_in_the_past_records_missed_and_runs_nothing(tmp_path):
    tasks = build_sleeper(tmp_path)
    code = local.run_local(
        tasks, not_after=clock.now() - timedelta(seconds=1), schedule_id="scut-test-missed"
    )
    assert code == 0
    out = json.loads(outcome.path(tasks, "scut-test-missed").read_text())
    assert out["outcome"] == "missed"
    assert not (tmp_path / "markers").exists()
    assert all(t["status"] == "pending" for t in tasks_of(tasks))


def test_a_locked_task_set_is_not_run(tmp_path):
    tasks = build_sleeper(tmp_path)
    with common.task_lock(tasks) as held:
        assert held
        code = local.run_local(tasks, schedule_id="scut-test-locked")
    assert code == common.LOCKED
    out = json.loads(outcome.path(tasks, "scut-test-locked").read_text())
    assert out["outcome"] == "locked"
    assert not (tmp_path / "markers").exists()


# --------------------------------------------------------------------------
# agent-help
# --------------------------------------------------------------------------


def test_agent_help_documents_every_state():
    text = agent_help.text()
    missing = [s for s in outcome.State if f"`{s}`" not in text]
    assert not missing, f"agent-help does not document state(s) {missing}"


def test_install_skill_is_thin_idempotent_and_polite(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    p = agent_help.install_skill()
    assert p == tmp_path / "skills" / "scut" / "SKILL.md"
    first = p.read_text()
    assert "scut agent-help" in first
    assert first.startswith("---\nname: scut\n")
    assert agent_help.install_skill().read_text() == first
    p.write_text("someone else's skill")
    with pytest.raises(Refusal):
        agent_help.install_skill()


def test_skill_staleness_follows_the_manual_not_the_version(tmp_path, monkeypatch):
    """A new version alone (every commit, under hatch-vcs) is not staleness."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    warnings: list[str] = []
    monkeypatch.setattr("scut.agents.manual.logger.warning", warnings.append)
    p = agent_help.install_skill()
    fresh = p.read_text()

    p.write_text(fresh.replace(__version__, "0.0.1.dev9+gdeadbeef"))
    agent_help.warn_if_skill_stale()
    assert warnings == []

    p.write_text(fresh.replace(agent_help._text_hash(), "000000000000"))
    agent_help.warn_if_skill_stale()
    assert len(warnings) == 1

    # A skill from before the hash existed: version only.
    p.write_text(fresh.replace(f" {agent_help._text_hash()};", ";"))
    agent_help.warn_if_skill_stale()
    assert len(warnings) == 2


def test_agent_help_under_claude_code_asks_once_to_recommend_a_deny_rule(monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["agent-help", "--json"]) == 0
    advice = json.loads(capsys.readouterr().out)["tell_the_user"]
    assert f'"Read(/{settings.config_path().parent}/**)"' in advice  # an absolute rule: //
    assert "Do not add the rules yourself" in advice
    # Said once per user, not on every session.
    assert cli.main(["agent-help", "--json"]) == 0
    assert "tell_the_user" not in json.loads(capsys.readouterr().out)


def test_agent_help_outside_claude_code_recommends_nothing(capsys):
    assert cli.main(["agent-help", "--json"]) == 0
    assert "tell_the_user" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("rule", "covers"),
    [
        ("Read(~/.config/scut/**)", True),
        ("Read(~/.config/**)", True),
        ("Read(~/**)", True),
        ("Read(//**)", True),
        ("Edit(~/.config/scut/**)", False),  # stops writes, not reads
        ("Read(~/.config/scut/alerts.toml)", False),  # not the url_files beside it
        ("Read(/.config/scut/**)", False),  # relative to ~/.claude, not to ~
        ("Read(~/.config/scutter/**)", False),
    ],
)
def test_a_deny_rule_is_recognised_only_if_it_covers_the_config_dir(
    tmp_path, monkeypatch, rule, covers
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"deny": ["Bash(rm:*)", rule]}}))
    assert agent_help._denies_reading(settings, tmp_path / ".config" / "scut") is covers


def test_a_missing_or_odd_settings_file_is_no_deny_rule(tmp_path):
    settings = tmp_path / "settings.json"
    assert not agent_help._denies_reading(settings, tmp_path)
    for text in ("not json", "[]", '{"permissions": []}', '{"permissions": {"deny": "x"}}'):
        settings.write_text(text)
        assert not agent_help._denies_reading(settings, tmp_path)


def test_agent_help_says_nothing_when_the_rule_is_there(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    config_dir = settings.config_path().parent
    rule = f"Read(/{config_dir}/**)"  # // and an absolute path
    (tmp_path / "settings.json").write_text(json.dumps({"permissions": {"deny": [rule]}}))
    assert cli.main(["agent-help"]) == 0
    assert "## Tell the user" not in capsys.readouterr().out


def build_one(root: Path, command: list[str]) -> Path:
    """A one-task sweep that runs `command` as its program."""
    (root / "input.txt").touch()
    toml = root / "c.toml"
    toml.write_text(f"""\
experiment_root = "{root}/exp"

[input.one]
arguments = ["x", "path|{root}/input.txt"]

[program.p]
command = {json.dumps(command)}

[slurm]
experiment_name = "t{uuid.uuid4().hex[:8]}"
partition = "any"
account = "any"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
""")
    assert cli.main(["build", str(toml)]) == 0
    return (root / "exp" / "latest" / "tasks.json").resolve()


def survivors(pattern: str) -> list[str]:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False)
    return r.stdout.split()


@pytest.mark.parametrize("kind", ["python", "shell", "ignores-sigterm"])
def test_a_stop_leaves_no_process_of_the_task(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(local, "KILL_GRACE", 2)
    secs = f"{600 + int(uuid.uuid4().int % 10**6) / 10**6:.6f}"  # findable by pgrep
    prog = tmp_path / "prog.py"
    prog.write_text(
        "import signal, subprocess\n"
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if kind == "ignores-sigterm" else "")
        + f"subprocess.run(['sleep', '{secs}'])\n"
    )
    command = ["sh", "-c", f"sleep {secs}; true"] if kind == "shell" else ["python3", str(prog)]
    tasks = build_one(tmp_path, command)
    try:
        t0 = time.monotonic()
        local.run_local(tasks, until=clock.now() + timedelta(seconds=2))
        assert not survivors(f"sleep {secs}"), "the program's child outlived the stop"
        assert time.monotonic() - t0 < 20
        [t] = tasks_of(tasks)
        assert t["status"] == "pending"
        assert t["interrupted"]
        if kind != "ignores-sigterm":  # SIGKILLed wrappers record nothing
            assert any(e.get("type") == "meta" and e.get("signal") == 15 for e in events_of(t))
    finally:
        subprocess.run(["pkill", "-KILL", "-f", f"sleep {secs}"], check=False)
