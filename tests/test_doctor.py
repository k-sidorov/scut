"""`scut doctor`: one read-only report, which degrades to "unknown" and never crashes.

Slurm's answers are faked here, as in test_submit.py.  The outputs below are
shaped like DelftBlue's, not copied from it.  A ``doctor.json`` from a real
cluster keeps every command's raw output (``raw``), and
``Machine.replaying(report["raw"])`` runs the doctor on it again: the way to
turn a user's report into a test of their cluster.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import timedelta

import pytest

from scut import cli, doctor, host, limits, tasks
from scut.doctor import Finding, Partition, Verdict, local
from scut.doctor.machine import Failure, Machine, Timeout
from scut.doctor.machine import run as run_command
from scut.doctor.queries import WrapperQuery, config_seconds, parse_nodes, shortest_time_limit
from scut.markup import Badge, Bullets, Cell, Code, Paragraph, Plain, Strong, Table, Tone
from scut.submit import slurm

QOS = "normal||500|||\nlong|||||7-00:00:00\n"
ASSOC = "research-eemcs-st||normal\n"
# sinfo -N: a node per line, so the doctor counts them (two in compute).
SINFO = """\
n1|compute*|2-00:00:00|cascadelake
n2|compute*|2-00:00:00|cascadelake
n3|compute-p2|5-00:00:00|zen3
"""
#: With DelftBlue's settings for the end of a job (docs/clusters/delftblue.rst).
CONFIG = """ClusterName             = delftblue
JobRequeue              = 1
KillWait                = 120 sec
MaxArraySize            = 1001
OverTimeLimit           = 0 min
PreemptMode             = OFF
PreemptType             = (null)
ProctrackType           = proctrack/cgroup
UnkillableStepTimeout   = 60 sec
"""

ANSWERS = {
    ("sbatch", "--version"): "slurm 23.02.7\n",
    ("sacctmgr", "show", "qos"): QOS,
    ("sacctmgr", "show", "assoc"): ASSOC,
    ("scontrol", "show", "config"): CONFIG,
    ("sacctmgr", "list", "user"): "research-eemcs-st|64|1000|5-00:00:00|cpu=2400\n",
    (
        "scontrol",
        "show",
        "partition",
    ): "PartitionName=compute\n   Default=YES QoS=N/A MaxTime=2-00:00:00\n",
    ("sacctmgr", "show", "user"): "innovation\n",
    ("sinfo",): SINFO,
    ("sacct",): "",
}


def _fake(monkeypatch, answers=ANSWERS, *, fail=(), hang=(), missing=()):
    """Fake every command doctor runs; `fail`, `hang` and `missing` name the
    commands (by argv[0]) that exit 1, time out, or are not installed."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        assert kwargs.get("timeout"), f"{argv[0]} was run without a timeout"
        if argv[1:2] == ["-c"]:  # the wrapper python's version probe
            return subprocess.CompletedProcess(argv, 0, "3 11 4\n", "")
        if argv[0] in missing:  # as subprocess raises it
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        if argv[0] in hang:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if argv[0] in fail:
            return subprocess.CompletedProcess(argv, 1, "", "Unable to contact controller\n")
        for prefix, out in answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(argv, 0, out, "")
        pytest.fail(f"unexpected command {argv}")

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    return calls


def _report(capsys) -> dict:
    assert cli.main(["doctor", "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _finding(report: dict, topic: str) -> dict:
    (found,) = [f for f in report["findings"] if f["topic"] == topic]
    return found


def test_reports_what_scut_infers_on_a_slurm_host(monkeypatch, capsys):
    calls = _fake(monkeypatch)
    report = _report(capsys)
    assert _finding(report, "slurm version")["value"] == "slurm 23.02.7"
    # The job QOS comes before the association: its 500 overrides the 1000.
    quota = _finding(report, "submit quota")
    assert (quota["value"], quota["verdict"]) == ("500", "ok")
    assert quota["note"] == (
        "500 from job QOS normal; overrides association research-eemcs-st 1000; "
        "job QOS normal: the account's default QOS; partition compute"
    )
    # The partition's MaxTime caps the association's 5 days.
    wall = _finding(report, "max wall time")
    assert wall["value"] == "2-00:00:00"
    assert "partition compute MaxTime" in wall["note"]
    assert _finding(report, "MaxArraySize")["verdict"] == "ok"
    assert _finding(report, "sacct")["value"] == "answers"
    assert "Python 3.11.4" in _finding(report, "wrapper python3")["value"]
    assert report["partitions"][0] == {
        "name": "compute",
        "default": True,
        "nodes": 2,
        "time_limit_text": "2-00:00:00",
        "time_limit_minutes": 2 * 24 * 60,
        "features": ["cascadelake"],
    }
    assert report["associations"] == [
        {"account": "research-eemcs-st", "qos": "", "default_qos": "normal"}
    ]
    # Each command once, and nothing that changes anything.
    names = [tuple(c[:3]) for c in calls if c[1:2] != ["-c"]]
    assert len(names) == len(set(names))
    assert not any(c[0] in ("sbatch", "scancel") and c[1] != "--version" for c in calls)


def test_text_report_has_the_tables(monkeypatch, capsys):
    _fake(monkeypatch)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "Partitions" in out
    assert "compute-p2" in out
    assert "research-eemcs-st" in out


MANY_QOS = "normal||1000|||\nshort||200|||\n"


def test_quota_comes_from_your_default_qos_when_several_set_one(monkeypatch, capsys):
    _fake(
        monkeypatch,
        {
            **ANSWERS,
            ("sacctmgr", "show", "qos"): MANY_QOS,
            ("sacctmgr", "show", "assoc"): "nq46|normal,short|short\n",
            ("sacctmgr", "list", "user"): "",  # no association limits
        },
    )
    quota = _finding(_report(capsys), "submit quota")
    assert (quota["value"], quota["verdict"]) == ("200", "ok")
    assert quota["note"].startswith("200 from job QOS short; job QOS short: the account's default")


def test_a_guessed_quota_says_so(monkeypatch, capsys):
    """No associations: scut's old first-row rule, flagged."""
    _fake(
        monkeypatch,
        {
            **ANSWERS,
            ("sacctmgr", "show", "qos"): MANY_QOS,
            ("sacctmgr", "show", "assoc"): "",
            ("sacctmgr", "list", "user"): "",
        },
    )
    report = _report(capsys)
    quota = _finding(report, "submit quota")
    assert (quota["value"], quota["verdict"]) == ("1000", "warn")
    assert "the first QOS that sets one" in quota["note"]
    assert quota["remedy"] == "set [slurm] qos to the one your jobs use"
    assert _finding(report, "associations")["verdict"] == "warn"


def test_no_maxsubmit_anywhere_reports_the_fallback(monkeypatch, capsys):
    _fake(
        monkeypatch,
        {**ANSWERS, ("sacctmgr", "show", "qos"): "normal|||||\n", ("sacctmgr", "list", "user"): ""},
    )
    quota = _finding(_report(capsys), "submit quota")
    assert quota["value"] == f"{slurm.FALLBACK_QUOTA} (fallback)"
    assert quota["verdict"] == "warn"


def test_a_small_max_array_size_caps_the_arrays(monkeypatch, capsys):
    _fake(monkeypatch, {**ANSWERS, ("scontrol", "show", "config"): "MaxArraySize = 501\n"})
    found = _finding(_report(capsys), "MaxArraySize")
    assert (found["value"], found["verdict"]) == ("501", "info")
    assert found["note"] == "scut's arrays are at most 501"


def test_max_array_tasks_is_reported_with_max_array_size(monkeypatch, capsys):
    config = "MaxArraySize = 5001\nSchedulerParameters = defer,max_array_tasks=2000\n"
    _fake(monkeypatch, {**ANSWERS, ("scontrol", "show", "config"): config})
    found = _finding(_report(capsys), "MaxArraySize")
    assert (found["value"], found["verdict"]) == ("5001, max_array_tasks 2000", "ok")
    assert "can raise that to 2000" in found["note"]


def test_the_default_account_is_reported(monkeypatch, capsys):
    _fake(monkeypatch)
    found = _finding(_report(capsys), "default account")
    assert found["value"] == "innovation"


@pytest.mark.parametrize(
    ("kind", "why"),
    [
        ("missing", "could not be run: No such file or directory"),
        ("hang", "did not answer within"),
        ("fail", "exited 1: Unable to contact controller"),
    ],
)
def test_a_command_that_does_not_answer_is_unknown_not_a_crash(monkeypatch, capsys, kind, why):
    every = ("sbatch", "sacctmgr", "scontrol", "sinfo", "sacct")
    _fake(monkeypatch, **{kind: every})
    report = _report(capsys)
    for topic in (
        "slurm version",
        "submit quota",
        "MaxArraySize",
        "end of a job",
        "associations",
        "partitions",
    ):
        found = _finding(report, topic)
        assert found["verdict"] == "unknown", topic
        assert why in found["note"], topic
    assert _finding(report, "sacct")["verdict"] == "warn"


def test_without_slurm_only_local_facts_are_gathered(monkeypatch, capsys, tmp_path):
    uid = os.getuid()
    paths = {
        "proc/cpuinfo": "processor: 1\nmodel name: excluded\n\nprocessor: 2\nmodel name: allowed",
        "proc/meminfo": "MemTotal: 32 kB\nMemAvailable: 16 kB\nSwapTotal: 8 kB\nSwapFree: 0 kB",
        "proc/loadavg": "1.02 0.92 0.80 1/100 99",
        "proc/pressure/cpu": "some avg10=2.00 avg60=1.00 avg300=0.25 total=2450",
        "sys/devices/system/cpu/cpu2/topology/thread_siblings_list": "2,6",
        "sys/devices/system/cpu/cpu6/topology/thread_siblings_list": "2,6",
        "sys/fs/cgroup/test.slice/user.service/cgroup.controllers": "cpu memory pids",
        "sys/fs/cgroup/test.slice/cpu.max": "50000 100000",
        "sys/fs/cgroup/test.slice/memory.max": "max",
    }
    for name, value in paths.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    monkeypatch.setattr(local, "PROC", tmp_path / "proc")
    monkeypatch.setattr(local, "SYS", tmp_path / "sys")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {2, 6})
    calls = _fake(
        monkeypatch,
        {
            ("systemctl", "--user", "show", "--property=Version", "--value"): "260",
            ("loginctl", "show-user", str(uid), "--property=Linger", "--value"): "no",
            (
                "systemctl",
                "show",
                f"user-{uid}.slice",
                "--property=ControlGroup",
                "--value",
            ): "/test.slice",
            (
                "systemctl",
                "show",
                f"user@{uid}.service",
                "--property=ControlGroup",
                "--value",
            ): "/test.slice/user.service",
        },
    )
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    report = _report(capsys)
    assert all(c[1:2] == ["-c"] or c[0] in {"systemctl", "loginctl"} for c in calls)
    assert _finding(report, "local CPU")["value"] == "allowed; logical CPUs: 2; physical cores: 1"
    assert _finding(report, "host memory")["value"] == (
        "total: 32 kB; available: 16 kB; swap total: 8 kB; swap free: 0 kB"
    )
    assert _finding(report, "host load snapshot")["value"] == "1.02 / 0.92 / 0.80"
    assert "avg10=2.00" in _finding(report, "host CPU pressure snapshot")["value"]
    assert _finding(report, "systemd user manager")["value"] == "reachable"
    assert _finding(report, "user lingering")["verdict"] == "warn"
    assert _finding(report, "user manager controllers")["value"] == "cpu memory pids"
    assert _finding(report, "user slice cpu.max")["value"] == "50000 100000"
    assert _finding(report, "user slice memory.max")["value"] == "max"
    assert report["partitions"] == report["qos"] == report["associations"] == []
    assert cli.main(["doctor", "--json", "--todo"]) == 0
    todo = json.loads(capsys.readouterr().out)["todo"]
    assert f"`sudo loginctl enable-linger {Machine().user}`" in next(
        f["remedy"] for f in todo if f["topic"] == "user lingering"
    )
    assert all(f["verdict"] in {"warn", "unknown"} for f in todo)


def test_local_doctor_unavailable_sources_are_unknown(monkeypatch, capsys, tmp_path):
    _fake(monkeypatch, missing=("systemctl", "loginctl"))
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    monkeypatch.setattr(local, "PROC", tmp_path)
    monkeypatch.setattr(local, "SYS", tmp_path)

    def no_affinity(pid):
        raise OSError("not available")

    monkeypatch.setattr(os, "sched_getaffinity", no_affinity)
    report = _report(capsys)
    for topic in (
        "local CPU",
        "host memory",
        "host load snapshot",
        "host CPU pressure snapshot",
        "systemd user manager",
        "user lingering",
        "user manager controllers",
        "user slice memory.max",
        "user slice cpu.max",
    ):
        assert _finding(report, topic)["verdict"] == "unknown"
    for topic, command in (
        ("systemd user manager", "systemctl"),
        ("user lingering", "loginctl"),
        ("user manager controllers", "systemctl"),
        ("user slice memory.max", "systemctl"),
        ("user slice cpu.max", "systemctl"),
    ):
        assert _finding(report, topic)["note"].startswith(f"`{command}` could not be run")


def test_a_unit_without_a_cgroup_is_unknown(monkeypatch):
    # systemctl answers, with nothing, for a unit that is not running.
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    _fake(
        monkeypatch,
        {
            ("systemctl", "show", unit, "--property=ControlGroup", "--value"): ""
            for unit in ("user-1000.slice", "user@1000.service")
        },
    )
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    found = local.CgroupQuery()(Machine())
    assert [f.verdict for f in found] == [Verdict.UNKNOWN] * 3


def test_the_local_queries_say_nothing_on_a_slurm_host(monkeypatch):
    calls = _fake(monkeypatch)  # a Slurm host
    local_queries = [q for q in doctor.queries() if isinstance(q, local.LocalQuery)]
    assert len(local_queries) == 5
    assert [f for q in local_queries for f in q(Machine())] == []
    assert calls == []


def test_a_python_below_the_floor_is_reported_not_refused(monkeypatch, capsys):
    _fake(monkeypatch)
    real = subprocess.run

    def old_python(argv, **kwargs):
        if argv[1:2] == ["-c"]:
            return subprocess.CompletedProcess(argv, 0, "3 6 8\n", "")
        return real(argv, **kwargs)

    monkeypatch.setattr("subprocess.run", old_python)
    found = _finding(_report(capsys), "wrapper python3")
    assert found["verdict"] == "warn"
    assert "3.6.8" in found["value"]


def test_tmpdirs_are_reported(monkeypatch, capsys):
    _fake(monkeypatch)
    monkeypatch.setenv("TMPDIR", "/tmp/job42")
    monkeypatch.delenv("TEMPDIR", raising=False)
    found = _finding(_report(capsys), "temporary dirs")
    assert found["value"] == "TMPDIR=/tmp/job42, TEMPDIR=(unset)"


def test_doctor_writes_nothing_here(tmp_path, monkeypatch, capsys):
    _fake(monkeypatch)
    monkeypatch.chdir(tmp_path)
    _report(capsys)
    assert list(tmp_path.iterdir()) == []


def test_delftblue_limits_per_account_name_their_level(monkeypatch, capsys):
    """DelftBlue's real setup (tests/fixtures/qos/delftblue.*): per account,
    each limit with the level of Slurm's hierarchy that set it."""
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures" / "qos"
    _fake(
        monkeypatch,
        {
            **ANSWERS,
            ("sacctmgr", "show", "qos"): (fixtures / "delftblue.qos").read_text(),
            ("sacctmgr", "show", "assoc"): (fixtures / "delftblue.assoc").read_text(),
            ("sacctmgr", "list", "user"): (fixtures / "delftblue.limits").read_text(),
            ("scontrol", "show", "partition"): "PartitionName=compute-p2 Default=YES QoS=N/A\n",
        },
    )
    report = _report(capsys)
    research = _finding(report, "submit quota (research-eemcs-st)")
    assert (research["value"], research["verdict"]) == ("10000", "ok")
    assert research["note"].startswith(
        "10000 from job QOS normal; overrides association research-eemcs-st 1000"
    )
    assert "flags DenyOnLimit" in research["note"]
    assert _finding(report, "running at once (research-eemcs-st)")["value"] == "64"
    wall = _finding(report, "max wall time (research-eemcs-st)")
    assert wall["value"] == "5-00:00:00"
    assert "rejected at submit (DenyOnLimit)" in wall["note"]

    assert _finding(report, "submit quota (innovation)")["value"] == "10000"
    slow = _finding(report, "running at once (innovation)")
    assert (slow["value"], slow["verdict"]) == ("1", "warn")
    assert "runs 1 task at a time" in slow["note"]
    # innovation is the default account, and research-eemcs-st runs more: the
    # fix is per campaign, and the warning says which account to name there.
    assert "It is your default account" in slow["note"]
    assert "research-eemcs-st runs 64 at a time" in slow["note"]
    assert slow["remedy"].startswith(
        'set [slurm] account = "research-eemcs-st" in each campaign\'s sweep.toml'
    )
    assert report["qos"][1]["flags"] == "DenyOnLimit,RequiresReservation"


def _slow_and_fast(monkeypatch, default):
    """innovation (MaxJobs 1) and research (64), with `default` as the
    default account; the finding for innovation."""
    _fake(
        monkeypatch,
        {
            **ANSWERS,
            ("sacctmgr", "show", "assoc"): "innovation||normal\nresearch||normal\n",
            ("sacctmgr", "list", "user"): "innovation|1|10||\nresearch|64|1000||\n",
            ("sacctmgr", "show", "user"): f"{default}\n",
        },
    )


def test_a_slow_account_that_is_not_the_default_is_only_info(monkeypatch, capsys):
    _slow_and_fast(monkeypatch, "research")
    slow = _finding(_report(capsys), "running at once (innovation)")
    assert (slow["verdict"], slow["remedy"]) == ("info", "")
    assert "only a campaign whose [slurm] account names it" in slow["note"]


def test_a_slow_account_with_no_faster_one_says_to_request_one(monkeypatch, capsys):
    _fake(
        monkeypatch,
        {
            **ANSWERS,
            ("sacctmgr", "show", "assoc"): "innovation||normal\n",
            ("sacctmgr", "list", "user"): "innovation|1|10||\n",
        },
    )
    slow = _finding(_report(capsys), "running at once")
    assert slow["verdict"] == "warn"
    assert slow["remedy"].startswith("request a project or research account")
    assert "in each campaign's sweep.toml" in slow["remedy"]


def test_a_command_asked_twice_runs_once(monkeypatch):
    """Several queries read the same output (the QOS table is a finding and a
    table); the machine runs each command once, whoever asks."""
    calls = _fake(monkeypatch)
    machine = Machine(user="someone")
    first = machine.run(["sinfo", "-h"])
    assert machine.run(["sinfo", "-h"]) is first
    assert calls == [["sinfo", "-h"]]


def test_outcomes_say_why_there_is_nothing_to_read():
    assert run_command(["/nonexistent/scut-doctor-test"]) == Failure(
        "/nonexistent/scut-doctor-test", "No such file or directory", None
    )
    assert Failure("sacct", "", 1).why() == "`sacct` exited 1: no message"
    assert Timeout("sinfo", 20).why() == "`sinfo` did not answer within 20 s"
    assert Timeout("sinfo", 20).text() == Failure("sinfo", "x", 1).text() == ""


def test_partitions_are_typed_from_sinfo():
    (p,) = Partition.of(parse_nodes("g1|gpu|infinite|(null)\n"))
    assert (p.name, p.default, p.nodes, p.time_limit, p.features) == ("gpu", False, 1, None, ())
    (q,) = Partition.of(parse_nodes("c1|compute*|1:30:00|zen3,avx2\n"))
    assert (q.default, q.time_limit, q.features) == (True, timedelta(minutes=90), ("zen3", "avx2"))


def test_a_partition_is_its_node_sets_counted_in_the_order_sinfo_listed_them():
    nodes = parse_nodes(
        "a1|comp*|1:00:00|amd\ni1|comp*|1:00:00|intel\na2|comp*|1:00:00|amd\na1|short|30|amd\n"
    )
    assert [(p.name, p.features, p.nodes) for p in Partition.of(nodes)] == [
        ("comp", ("amd",), 2),
        ("comp", ("intel",), 1),
        ("short", ("amd",), 1),
    ]


def test_a_partition_that_mixes_node_kinds_is_reported_before_a_campaign(monkeypatch, capsys):
    mixed = "a1|comp*|1:00:00|amd,EPYC\ni1|comp*|1:00:00|intel,Xeon\na1|short|30|amd,EPYC\n"
    _fake(monkeypatch, {**ANSWERS, ("sinfo",): mixed})
    report = _report(capsys)
    found = _finding(report, "node kinds (comp)")
    assert found["value"] == "2 feature sets: amd,EPYC; intel,Xeon"
    assert (found["verdict"], found["remedy"]) == (
        "info",
        "if you compare timings in this partition, set [slurm] constraint to a feature of one kind",
    )
    # short has one kind of node, so nothing to say about it.
    assert not any(f["topic"] == "node kinds (short)" for f in report["findings"])


def test_node_kinds_only_for_partitions_you_may_use(monkeypatch, capsys):
    """M3 has 17 partitions, most for one group: listing their kinds of node
    put eleven items in the to-do list of someone who can use two."""
    # PENDING: shaped like M3's output, not copied from it; replace with the
    # raw outputs of Jip's next `scut doctor --json` (Machine.replaying, #76).
    mixed = (
        "a1|comp*|1:00:00|amd\ni1|comp*|1:00:00|intel\na2|gpu|1:00:00|amd\ni2|gpu|1:00:00|intel\n"
    )
    partitions = (
        "PartitionName=comp AllowAccounts=ALL\nPartitionName=gpu AllowAccounts=gpu-owners\n"
    )
    _fake(
        monkeypatch,
        {**ANSWERS, ("sinfo",): mixed, ("scontrol", "show", "partition"): partitions},
    )
    topics = [f["topic"] for f in _report(capsys)["findings"]]
    assert "node kinds (comp)" in topics
    assert "node kinds (gpu)" not in topics


def test_a_feature_every_kind_has_is_named_once_not_in_each_kind(monkeypatch, capsys):
    # PENDING: shaped like M3's output, not copied from it; replace with the
    # raw outputs of Jip's next `scut doctor --json` (Machine.replaying, #76).
    mixed = "a1|comp*|1:00:00|amd,EPYC9534,r9\ni1|comp*|1:00:00|Xeon-Gold-6338,intel,r9\n"
    _fake(monkeypatch, {**ANSWERS, ("sinfo",): mixed})
    found = _finding(_report(capsys), "node kinds (comp)")
    assert found["value"] == "2 feature sets: amd,EPYC9534; Xeon-Gold-6338,intel"
    assert found["note"].endswith("every kind also has r9")


def test_wrap_py_is_shown_where_it_was_installed_not_where_a_link_leads(tmp_path, monkeypatch):
    """On M3, /projects/<id> is a link to /fs04/<id>; people know the first."""
    real = tmp_path / "fs04" / "scut"
    real.mkdir(parents=True)
    (tmp_path / "projects").symlink_to(tmp_path / "fs04")
    monkeypatch.setattr(tasks, "__file__", str(tmp_path / "projects" / "scut" / "tasks.py"))
    found = WrapperQuery()._wrap_py()
    assert found.value == str(tmp_path / "projects" / "scut" / "wrap.py")


def test_a_failing_sinfo_is_unknown_in_the_doctor_too(monkeypatch, capsys):
    _fake(monkeypatch, fail=("sinfo",))
    found = _finding(_report(capsys), "partitions")
    assert found["verdict"] == "unknown"
    assert "`scut nodes` will leave node features empty" in found["note"]


def _cells(*texts: str) -> tuple[Cell, ...]:
    return tuple(Cell.of(Plain(t)) for t in texts)


def test_the_report_is_its_findings_then_a_table_per_slurm_listing():
    """Which blocks, in which order; how they look is the writers' (test_writers.py)."""
    finding = Finding("submit quota", "500", Verdict.OK, "from job QOS normal")
    compute = Partition("compute", True, 200, "2-00:00:00", timedelta(days=2), ("zen3", "avx2"))
    report = doctor.Report(
        "1.0",
        [finding],
        partitions=[compute],
        associations=[limits.Association("research", "normal", "normal")],
    )
    title, heading, findings, *tables = doctor.document(report).blocks
    assert title == Paragraph.of(
        Strong("scut doctor"), Plain(" (scut 1.0): what scut infers about this machine")
    )
    assert heading == Paragraph.of(Strong("Looks right"), Plain(" (1)"))
    assert findings == Bullets((finding.item(),))
    # Each listing with rows: a title naming the command it came from, then
    # the table.  QOS and account limits have no rows here, so no blocks.
    assert tables == [
        Paragraph.of(Strong("Partitions"), Plain(" ("), Code("sinfo"), Plain(")")),
        Table(
            _cells("partition", "default", "nodes", "time limit", "features"),
            (_cells("compute", "yes", "200", "2-00:00:00", "zen3, avx2"),),
        ),
        Paragraph.of(
            Strong("Your associations"), Plain(" ("), Code("sacctmgr show assoc"), Plain(")")
        ),
        Table(_cells("account", "qos", "default qos"), (_cells("research", "normal", "normal"),)),
    ]


#: Findings as queries might give them: tiers interleaved, two of them with a remedy.
MIXED = [
    Finding("a", "1", Verdict.INFO),
    Finding("b", "2", Verdict.OK),
    Finding("c", "3", Verdict.WARN, "why c", "fix c"),
    Finding("d", "4", Verdict.INFO, "", "check d"),
    Finding("e", "5", Verdict.UNKNOWN),
    Finding("f", "6", Verdict.WARN),
]


def test_findings_are_grouped_by_verdict_warnings_first_in_their_given_order():
    _title, todo_heading, _todo, *tiers = doctor.document(doctor.Report("1.0", MIXED)).blocks
    assert todo_heading == Paragraph.of(Strong("To do"))
    by = {f.topic: f for f in MIXED}
    assert tiers == [
        Paragraph.of(Strong("Needs a look"), Plain(" (2)")),
        Bullets((by["c"].item(), by["f"].item())),
        Paragraph.of(Strong("Could not find out"), Plain(" (1)")),
        Bullets((by["e"].item(),)),
        # Two of a tier keep the order the queries gave them: a before d.
        Paragraph.of(Strong("Worth knowing"), Plain(" (2)")),
        Bullets((by["a"].item(), by["d"].item())),
        Paragraph.of(Strong("Looks right"), Plain(" (1)")),
        Bullets((by["b"].item(),)),
    ]


def test_every_remedy_is_in_one_to_do_list_most_pressing_first():
    report = doctor.Report("1.0", MIXED)
    assert [f.topic for f in report.todo()] == ["c", "d"]
    _title, _heading, todo, *_ = doctor.document(report).blocks
    assert todo == Bullets(
        (
            (Paragraph.of(Strong("c"), Plain(": fix c")),),
            (Paragraph.of(Strong("d"), Plain(": check d")),),
        )
    )
    # --todo is that list alone, under the title.
    assert doctor.todo_document(report).blocks == (
        Paragraph.of(Strong("scut doctor"), Plain(" (scut 1.0): what to do on this machine")),
        todo,
    )


def test_with_nothing_to_do_the_report_says_so_and_has_no_to_do_list():
    report = doctor.Report("1.0", [Finding("b", "2", Verdict.OK)])
    assert Paragraph.of(Strong("To do")) not in doctor.document(report).blocks
    assert doctor.todo_document(report).blocks == (
        Paragraph.of(Strong("scut doctor"), Plain(" (scut 1.0): nothing to do on this machine")),
    )


def test_todo_json_lists_only_the_findings_with_a_remedy(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "examine", lambda **_: doctor.Report("1.0", MIXED))
    assert cli.main(["doctor", "--todo", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [(f["topic"], f["remedy"]) for f in out["todo"]] == [("c", "fix c"), ("d", "check d")]


def test_a_finding_is_a_list_item_with_its_note_after_it():
    head = Paragraph.of(Badge("warn", Tone.WARNING), Plain(" "), Strong("x"), Plain(": y"))
    # The remedy is the to-do list's, not the item's.
    assert Finding("x", "y", Verdict.WARN, "because", "do this").item() == (
        head,
        Paragraph.of(Plain("because")),
    )
    assert Finding("x", "y", Verdict.WARN).item() == (head,)


def test_what_slurm_does_at_the_time_limit_comes_from_the_same_config(monkeypatch, capsys):
    calls = _fake(monkeypatch)
    report = _report(capsys)
    assert _finding(report, "KillWait")["value"] == "120 s"
    assert _finding(report, "ProctrackType")["verdict"] == "ok"
    assert _finding(report, "OverTimeLimit")["value"] == "0 min"
    assert _finding(report, "UnkillableStepTimeout")["value"] == "60 sec"
    assert _finding(report, "JobRequeue")["value"] == "1"
    preemption = _finding(report, "preemption")
    assert (preemption["value"], preemption["verdict"]) == ("(null), mode OFF", "ok")
    assert sum(c[:3] == ["scontrol", "show", "config"] for c in calls) == 1


def test_kill_wait_gives_the_shortest_sensible_time_limit(monkeypatch, capsys):
    _fake(monkeypatch)
    # DelftBlue's 120 s is a fifth of 10 min.
    assert _finding(_report(capsys), "shortest time limit")["value"] == "10 min"


@pytest.mark.parametrize(
    ("kill_wait", "minutes"),
    # Slurm's default 30 s is a fifth of 2.5 min, and limits are whole minutes.
    [(30, 3), (120, 10), (0, 1), (1, 1)],
)
def test_the_shortest_time_limit_is_whole_minutes(kill_wait, minutes):
    assert shortest_time_limit(kill_wait) == minutes


def test_the_doctor_takes_no_campaign():
    with pytest.raises(SystemExit):
        cli.main(["doctor", "experiments/latest/tasks.json"])


@pytest.mark.parametrize(
    ("line", "topic", "verdict"),
    [
        ("ProctrackType = proctrack/pgid", "ProctrackType", "warn"),
        ("ProctrackType = proctrack/linuxproc", "ProctrackType", "info"),
        ("PreemptType = preempt/qos\nPreemptMode = REQUEUE", "preemption", "info"),
    ],
)
def test_end_of_job_settings_scut_was_not_built_for(monkeypatch, capsys, line, topic, verdict):
    _fake(monkeypatch, {**ANSWERS, ("scontrol", "show", "config"): f"{line}\n"})
    report = _report(capsys)
    assert _finding(report, topic)["verdict"] == verdict
    assert _finding(report, "KillWait")["verdict"] == "unknown"


def test_config_durations():
    assert [config_seconds(v) for v in ("120 sec", "2 min", "UNLIMITED", "")] == [
        120,
        120,
        None,
        None,
    ]


def test_json_has_each_commands_raw_output(monkeypatch, capsys):
    """For a cluster nobody here can log in to, the report is the test data."""
    _fake(monkeypatch)
    raw = _report(capsys)["raw"]
    assert raw["user"]
    by_command = {tuple(c["argv"][:3]): c for c in raw["commands"]}
    config = by_command[("scontrol", "show", "config")]
    assert config == {"argv": limits.CONFIG_QUERY, "outcome": "answer", "stdout": CONFIG}


def test_a_failure_and_a_timeout_are_recorded_as_such(monkeypatch, capsys):
    _fake(monkeypatch, fail=("sinfo",), hang=("sacct",))
    commands = _report(capsys)["raw"]["commands"]
    (sinfo,) = [c for c in commands if c["argv"][0] == "sinfo"]
    (sacct,) = [c for c in commands if c["argv"][0] == "sacct"]
    assert sinfo["outcome"] == "failure"
    assert sinfo["return_code"] == 1
    assert sinfo["message"] == "Unable to contact controller\n"
    assert sacct == {"argv": sacct["argv"], "outcome": "timeout", "seconds": 20}


def test_a_recorded_report_replays_to_the_same_findings(monkeypatch, capsys):
    """Machine.replaying runs nothing: the recorded outputs answer instead."""
    _fake(monkeypatch, fail=("sinfo",))
    first = _report(capsys)

    def nothing_runs(argv, **kwargs):
        if argv[1:2] == ["-c"]:  # the wrapper's python: not a Slurm command
            return subprocess.CompletedProcess(argv, 0, "3 11 4\n", "")
        pytest.fail(f"ran {argv}")

    monkeypatch.setattr("subprocess.run", nothing_runs)
    again = doctor.examine(Machine.replaying(first["raw"])).to_json()
    assert again["findings"] == first["findings"]
    assert again["qos"] == first["qos"]


def test_a_command_missing_from_a_recording_fails_without_running():
    machine = Machine.replaying({"user": "jdekker", "commands": []})
    assert machine.run(["sinfo", "-h"]) == Failure("sinfo", "not in the recorded output", None)


@pytest.mark.parametrize(
    ("tres", "gpus"),
    [
        ("cpu=480,mem=2500G,node=10,billing=13105,gres/gpu=40", 40),
        ("cpu=5760,mem=22500G,node=90,billing=11385", None),
        ("", None),
    ],
)
def test_a_partitions_gpus_are_read_from_its_tres(tres, gpus):
    # DelftBlue, 2026-12-30; TRESBillingWeights names GRES/gpu on CPU partitions too.
    text = f"PartitionName=p TRES={tres}\n   TRESBillingWeights=CPU=1,GRES/gpu=300\n"
    [partition] = limits.parse_partitions(text)
    assert partition.gpus == gpus
