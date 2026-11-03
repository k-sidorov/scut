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

QOS = "normal|500|||\nlong||||7-00:00:00\n"
ASSOC = "research-eemcs-st||normal\n"
SINFO = "compute*|200|2-00:00:00|cascadelake\ncompute-p2|90|5-00:00:00|zen3\n"
CONFIG = "ClusterName             = delftblue\nMaxArraySize            = 1001\n"

ANSWERS = {
    ("sbatch", "--version"): "slurm 23.02.7\n",
    ("sacctmgr", "show", "qos"): QOS,
    ("sacctmgr", "show", "assoc"): ASSOC,
    ("scontrol", "show", "config"): CONFIG,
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
    quota = _finding(report, "submit quota")
    assert (quota["value"], quota["verdict"]) == ("500", "ok")
    assert "`normal`" in quota["note"]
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


def test_quota_names_the_qos_it_came_from_when_several_set_one(monkeypatch, capsys):
    """On a site with many QOS, scut's first-non-blank rule can pick the wrong
    one; doctor says which it picked and that others exist."""
    _fake(monkeypatch, {**ANSWERS, ("sacctmgr", "show", "qos"): "normal|1000|||\nshort|200|||\n"})
    quota = _finding(_report(capsys), "submit quota")
    assert (quota["value"], quota["verdict"]) == ("1000", "warn")
    assert "`normal`" in quota["note"]
    assert "short" in quota["note"]


def test_no_maxsubmitpu_anywhere_reports_the_fallback(monkeypatch, capsys):
    _fake(monkeypatch, {**ANSWERS, ("sacctmgr", "show", "qos"): "normal||||\n"})
    quota = _finding(_report(capsys), "submit quota")
    assert quota["value"] == f"{slurm.FALLBACK_QUOTA} (fallback)"
    assert quota["verdict"] == "warn"


def test_small_max_array_size_is_flagged(monkeypatch, capsys):
    _fake(monkeypatch, {**ANSWERS, ("scontrol", "show", "config"): "MaxArraySize = 501\n"})
    found = _finding(_report(capsys), "MaxArraySize")
    assert (found["value"], found["verdict"]) == ("501", "warn")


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


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("normal|500\n", slurm.SubmitQuota("normal", 500)),
        ("normal|\nlong|200\n", slurm.SubmitQuota("long", 200)),
        ("normal|\n", None),
        ("", None),
    ],
)
def test_parse_submit_quota_takes_the_first_qos_that_sets_one(stdout, expected):
    """Today's rule, unchanged: the first non-blank MaxSubmitPU."""
    assert slurm.parse_submit_quota(stdout) == expected


def test_get_submit_quota_reads_the_number(monkeypatch):
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "normal||\nlong|300\n", "")

    monkeypatch.setattr("scut.submit.slurm.subprocess.run", fake_run)
    assert slurm.get_submit_quota() == 300
    assert seen == [slurm.QOS_QUERY]
