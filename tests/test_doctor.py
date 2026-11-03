"""`scut doctor`: one read-only report, which degrades to "unknown" and never crashes.

Slurm's answers are faked here, as in test_submit.py.  The outputs below are
shaped like DelftBlue's, not copied from it.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from scut import cli, host
from scut.submit import slurm

QOS = "normal||500|||\nlong|||||7-00:00:00\n"
ASSOC = "research-eemcs-st||normal\n"
SINFO = "compute*|200|2-00:00:00|cascadelake\ncompute-p2|90|5-00:00:00|zen3\n"
CONFIG = "ClusterName             = delftblue\nMaxArraySize            = 1001\n"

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
        if argv[0] in missing:
            raise FileNotFoundError(argv[0])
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
        "name": "compute*",
        "nodes": "200",
        "time_limit": "2-00:00:00",
        "features": "cascadelake",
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
    assert "Partitions (sinfo):" in out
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
    assert "set [slurm] qos" in quota["note"]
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
    assert found["note"] == "scut caps its arrays at 501"


def test_the_default_account_is_reported(monkeypatch, capsys):
    _fake(monkeypatch)
    found = _finding(_report(capsys), "default account")
    assert found["value"] == "innovation"


@pytest.mark.parametrize(
    ("kind", "why"),
    [("missing", "not found"), ("hang", "did not answer"), ("fail", "exited 1")],
)
def test_a_command_that_does_not_answer_is_unknown_not_a_crash(monkeypatch, capsys, kind, why):
    every = ("sbatch", "sacctmgr", "scontrol", "sinfo", "sacct")
    _fake(monkeypatch, **{kind: every})
    report = _report(capsys)
    for topic in ("slurm version", "submit quota", "MaxArraySize", "associations", "partitions"):
        found = _finding(report, topic)
        assert found["verdict"] == "unknown", topic
        assert why in found["note"], topic
    assert _finding(report, "sacct")["verdict"] == "warn"


def test_without_slurm_only_local_facts_are_gathered(monkeypatch, capsys):
    calls = _fake(monkeypatch)
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    report = _report(capsys)
    assert all(c[1:2] == ["-c"] for c in calls), calls
    assert {f["topic"] for f in report["findings"]} == {
        "host",
        "wrapper python3",
        "wrap.py",
        "temporary dirs",
    }
    assert report["partitions"] == report["qos"] == report["associations"] == []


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
    assert report["qos"][1]["flags"] == "DenyOnLimit,RequiresReservation"
