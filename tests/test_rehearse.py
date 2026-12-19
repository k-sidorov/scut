"""scripts/rehearse.py (#65): git is real (a throwaway origin and checkout), and ``uv``, ``scut``,
``sacct``, ``squeue`` and ``gh`` are faked at the one place the script runs subprocesses."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rehearse.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rehearse", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["rehearse"] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


rehearse = _load()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


CHECK_PY = (
    "import sys\n"
    "print('found it' if len(sys.argv) > 2 else 'no sacct')\n"
    "sys.exit(0 if 'good' in open(sys.argv[1] + '/tasks.json').read() else 1)\n"
)


def _done(
    argv: list[str], out: str = "", rc: int = 0, err: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, rc, out, err)


class Cluster:
    """What the fakes answer, and what they were asked."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.sacct = ""  # stdout of sacct
        self.squeue = ""  # stdout of squeue
        self.squeue_rc = 0
        self.comments: list[str] = []
        self.hook_job = ""  # a campaign's end-of-campaign hook job id, once it has one
        self.mute_rc = 0  # what `scut alerts mute` answers
        self.muted_at_submit: list[bool] = []  # per `scut submit`: was the campaign muted yet?
        #: a campaign built on the ``against`` side is refused, as on a master without the feature
        self.refuse_against = True
        #: whether the campaign the fake scut builds says "good" (check.py's pass condition)
        self.good = {"pr": True, "against": False}

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        def done(out: str = "", rc: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
            return _done(argv, out, rc, err)

        if argv[0] == "uv":
            self.calls.append(argv)
            if argv[1] == "venv":
                (Path(argv[2]) / "bin").mkdir(parents=True)
            return done()
        if argv[0] == "sacct":
            self.calls.append(argv)
            return done("JobID|State|ExitCode|DerivedExitCode|Elapsed\n" + self.sacct)
        if argv[0] == "squeue":
            self.calls.append(argv)
            return done(self.squeue, self.squeue_rc, "squeue: error")
        if argv[0] == "gh":
            self.comments.append(input_text or "")
            return done()
        if argv[0].endswith("/bin/scut") or argv[:3] == [sys.executable, "-m", "scut.cli"]:
            assert env is not None
            self.envs.append(env)
            if "mute" in argv:
                if self.mute_rc == 0:
                    (Path(argv[-1]).parent / "MUTED.json").write_text("{}")
                return done("", self.mute_rc, "scut: no such command: mute\n")
            assert cwd is not None
            return self.scut(argv, cwd)
        return rehearse_run(argv, cwd=cwd, env=env, input_text=input_text, timeout=timeout)

    def scut(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        side = "against" if "/against/" in argv[0] else "pr"
        campaign = cwd / "experiments" / "1"
        if "build" in argv:
            if side == "against" and self.refuse_against:
                return _done(argv, "", 1, "scut: unknown table [feature]\n")
            campaign.mkdir(parents=True)
            word = "good" if self.good[side] else "bad"
            (campaign / "tasks.json").write_text(
                json.dumps({"word": word, "tasks": [{"id": "a", "slurm_job_id": None}]})
            )
            return _done(argv, json.dumps({"tasks_path": str(campaign / "tasks.json")}))
        self.muted_at_submit.append((campaign / "MUTED.json").exists())
        data = json.loads((campaign / "tasks.json").read_text())
        data["tasks"][0]["slurm_job_id"] = "555_0" if side == "pr" else "777_0"
        (campaign / "tasks.json").write_text(json.dumps(data))
        return _done(argv, "")


rehearse_run = rehearse.run


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cluster:
    """A bare origin with PR 7 (adds rehearsals/feature) on top of master (has rehearsals/old)."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-q", "-b", "master")
    (work / "rehearsals" / "old").mkdir(parents=True)
    (work / "rehearsals" / "old" / "sweep.toml").write_text("# old\n")
    (work / "rehearsals" / "old" / "check.py").write_text(CHECK_PY)
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "master")
    _git(work, "push", "-q", "origin", "master")
    _git(work, "checkout", "-q", "-b", "pr")
    (work / "rehearsals" / "feature").mkdir()
    (work / "rehearsals" / "feature" / "sweep.toml").write_text("# feature ${partition}\n")
    (work / "rehearsals" / "feature" / "check.py").write_text(CHECK_PY)
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "pr")
    _git(work, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    _git(work, "checkout", "-q", "master")

    cluster = Cluster()
    monkeypatch.setattr(rehearse, "REPO", work)
    monkeypatch.setattr(rehearse, "run", cluster.run)
    monkeypatch.setattr(rehearse.time, "sleep", lambda _s: None)
    monkeypatch.setattr(rehearse, "check_python", lambda: None)
    monkeypatch.setattr(rehearse.shutil, "which", lambda name: "/usr/bin/" + name)
    return cluster


def _main(root: Path, *args: str) -> int:
    return int(rehearse.main(["--root", str(root), *args]))


def _submit(root: Path, *extra: str) -> int:
    return _main(root, "submit", "7", "--against", "master", "-Dpartition=p", "-Daccount=a", *extra)


def test_submit_runs_the_changed_rehearsal_on_both_sides(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    assert _submit(root) == 0

    sides = {p.name for p in (root / "7").iterdir()}
    assert sides == {"pr", "against"}
    # Only what the PR adds, not master's own `old`; and the files come from the PR's commit.
    assert (root / "7" / "pr" / "feature").is_dir()
    assert not (root / "7" / "pr" / "old").exists()
    assert (root / "7" / "against" / "feature" / "check.py").read_text() == CHECK_PY
    assert (root / "7" / "pr" / "feature" / "venv").resolve() == (root / "7" / "pr" / "venv")

    pr = rehearse.Record.from_json((root / "7" / "pr" / "feature" / "rehearsal.json").read_text())
    assert (pr.state, pr.job_ids) == ("submitted", ["555"])
    against = rehearse.Record.from_json(
        (root / "7" / "against" / "feature" / "rehearsal.json").read_text()
    )
    assert against.state == "refused"
    assert "unknown table" in against.message
    assert against.commit != pr.commit  # the against side is master's scut

    installs = [c[-1] for c in world.calls if c[:3] == ["uv", "pip", "install"]]
    assert installs[0].endswith("@" + pr.commit)
    assert installs[1].endswith("@" + against.commit)
    # Its own state on every scut call: the maintainer's alert store is never written.
    assert {e["XDG_STATE_HOME"] for e in world.envs} == {
        str(root / "7" / "pr" / "state"),
        str(root / "7" / "against" / "state"),
    }
    assert "check 7" in capsys.readouterr().out


def test_submit_never_reinstalls_or_resubmits(world: Cluster, tmp_path: Path) -> None:
    root = tmp_path / "r"
    assert _submit(root) == 0
    with pytest.raises(rehearse.RehearseError, match="already submitted"):
        rehearse.cmd_submit(
            rehearse.parser().parse_args(
                ["--root", str(root), "submit", "7", "-Dpartition=p", "-Daccount=a"]
            )
        )
    # A venv at another commit is refused, not replaced.
    (root / "7" / "pr" / "commit").write_text("0" * 40 + "\n")
    with pytest.raises(rehearse.RehearseError, match="clean"):
        rehearse.prepare_venv(root / "7" / "pr", "1" * 40, "origin")


def test_submit_with_nothing_changed_asks_for_a_name(world: Cluster, tmp_path: Path) -> None:
    assert _main(tmp_path / "r", "submit", "master") == 2
    assert _main(tmp_path / "r", "submit", "7", "--only", "nope") == 2


def test_all_takes_every_rehearsal_at_the_commit(world: Cluster, tmp_path: Path) -> None:
    sha = rehearse.resolve("7")
    assert rehearse.choose(sha, "origin/master", [], True) == ["feature", "old"]
    assert rehearse.choose(sha, "origin/master", [], False) == ["feature"]


def test_check_waits_while_a_job_is_not_over(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    _submit(root)
    world.sacct = "555_0|RUNNING|0:0|0:0|00:01:00\n"
    assert _main(root, "check", "7") == rehearse.EXIT_NOT_YET
    assert "RUNNING" in capsys.readouterr().out
    world.sacct = ""  # not in sacct yet counts as not over
    assert _main(root, "check", "7") == rehearse.EXIT_NOT_YET
    one_call = [c for c in world.calls if c[0] == "sacct"]
    assert all(c[:5] == ["sacct", "-X", "-P", "-j", "555"] for c in one_call)


def test_check_passes_when_the_pr_passes_and_master_is_refused(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    _submit(root)
    world.sacct = "555_0|CANCELLED by 1000|0:0|0:0|00:03:01\n"
    assert _main(root, "check", "7", "--comment") == 0
    out = capsys.readouterr().out
    assert "**PASS**" in out
    assert "| feature | pr | CANCELLED by 1000 00:03:01 | found it | ok |" in out
    assert "refused: build:" in out
    assert (root / "7" / "pr" / "feature" / "sacct.txt").read_text().startswith("JobID|State")
    assert len(world.comments) == 1
    assert "**PASS**" in world.comments[0]


def test_check_fails_when_the_check_passes_on_master(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    world.refuse_against = False
    world.good["against"] = True  # a rehearsal that passes on master tests nothing
    _submit(root)
    world.sacct = "555_0|COMPLETED|0:0|0:0|00:01:00\n777_0|COMPLETED|0:0|0:0|00:01:00\n"
    assert _main(root, "check", "7") == 1
    assert "**FAIL**" in capsys.readouterr().out


def test_check_fails_when_the_pr_side_fails(world: Cluster, tmp_path: Path) -> None:
    root = tmp_path / "r"
    world.good["pr"] = False
    _submit(root)
    world.sacct = "555_0|FAILED|1:0|0:0|00:00:10\n"
    assert _main(root, "check", "7") == 1


@pytest.mark.parametrize(
    ("state", "over"),
    [
        ("TIMEOUT", True),
        ("CANCELLED by 1000", True),
        ("OUT_OF_MEMORY", True),
        ("PENDING", False),
        ("RUNNING", False),
        ("REQUEUED", False),
        ("SOMETHING_NEW", False),  # a state the documentation does not name is never guessed ended
    ],
)
def test_only_documented_ended_states_count_as_ended(state: str, over: bool) -> None:
    assert rehearse.ended([["1", state, "0:0", "0:0", "0:01"]]) is over


def test_clean_refuses_while_queued_and_cancels_nothing(world: Cluster, tmp_path: Path) -> None:
    root = tmp_path / "r"
    _submit(root)
    world.squeue = "555_0 compute rehearsal R\n"
    assert _main(root, "clean", "7") == 1
    assert (root / "7").exists()
    assert not any(c[0] == "scancel" for c in world.calls)
    world.squeue = ""
    assert _main(root, "clean", "7") == 0
    assert not (root / "7").exists()


def test_clean_does_not_read_a_squeue_failure_as_nothing_queued(
    world: Cluster, tmp_path: Path
) -> None:
    root = tmp_path / "r"
    _submit(root)
    world.squeue_rc = 1
    world.sacct = "555_0|RUNNING|0:0|0:0|00:01:00\n"
    assert _main(root, "clean", "7") == 1
    world.sacct = "555_0|COMPLETED|0:0|0:0|00:01:00\n"
    assert _main(root, "clean", "7") == 0


def test_local_runs_the_checkouts_scut_under_its_own_state(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The fake scut answers for `python -m scut.cli`; check.py is run for real, with no sacct file.
    world.good["pr"] = True
    assert _main(tmp_path / "r", "local", "old") == 0
    assert "no sacct" in capsys.readouterr().out
    assert "XDG_STATE_HOME" in world.envs[0]
    assert _main(tmp_path / "r", "local", "nope") == 2


@pytest.mark.parametrize(
    ("origin", "url"),
    [
        ("git@github.com:k-sidorov/scut.git", "git+ssh://git@github.com/k-sidorov/scut.git@abc"),
        (
            "ssh://git@github.com/k-sidorov/scut.git",
            "git+ssh://git@github.com/k-sidorov/scut.git@abc",
        ),
        ("https://github.com/k-sidorov/scut.git", "git+https://github.com/k-sidorov/scut.git@abc"),
        ("/srv/origin.git", "git+/srv/origin.git@abc"),
    ],
)
def test_pip_url_turns_an_scp_style_remote_into_a_url(origin: str, url: str) -> None:
    assert rehearse.pip_url(origin, "abc") == url


def test_check_runs_check_py_with_the_sides_state_dir(world: Cluster, tmp_path: Path) -> None:
    """campaign-started's check.py reads the alert store: the side's, not the maintainer's."""
    root = tmp_path / "r"
    _main(root, "submit", "7", "-Dpartition=p", "-Daccount=a")
    (root / "7" / "pr" / "feature" / "check.py").write_text(
        "import os, sys\n"
        "sys.exit(0 if os.environ['XDG_STATE_HOME'].endswith('/7/pr/state') else 1)\n"
    )
    world.sacct = "555_0|COMPLETED|0:0|0:0|00:00:10\n"
    assert _main(root, "check", "7") == 0


def test_alerts_are_on_for_one_rehearsal_and_off_for_several(
    world: Cluster, tmp_path: Path
) -> None:
    assert _main(tmp_path / "one", "submit", "7", "-Dpartition=p", "-Daccount=a") == 0
    assert world.muted_at_submit == [False]
    assert not list((tmp_path / "one").rglob("MUTED.json"))

    world.muted_at_submit.clear()
    assert _main(tmp_path / "all", "submit", "7", "--all", "-Dpartition=p", "-Daccount=a") == 0
    # Muted between build and submit, so that no job can push before it holds.
    assert world.muted_at_submit == [True, True]


def test_alerts_flags_override_the_default(world: Cluster, tmp_path: Path) -> None:
    quiet = ["submit", "7", "--no-alerts", "-Dpartition=p", "-Daccount=a"]
    assert _main(tmp_path / "quiet", *quiet) == 0
    assert world.muted_at_submit == [True]
    world.muted_at_submit.clear()
    loud = ["submit", "7", "--all", "--alerts", "-Dpartition=p", "-Daccount=a"]
    assert _main(tmp_path / "loud", *loud) == 0
    assert world.muted_at_submit == [False, False]


def test_a_campaign_that_cannot_be_muted_is_not_submitted(world: Cluster, tmp_path: Path) -> None:
    world.mute_rc = 2
    assert _main(tmp_path / "r", "submit", "7", "--no-alerts", "-Dpartition=p", "-Daccount=a") == 1
    assert world.muted_at_submit == []
    record = rehearse.Record.from_json(
        (tmp_path / "r" / "7" / "pr" / "feature" / "rehearsal.json").read_text()
    )
    assert (record.state, record.job_ids) == ("failed", [])
    assert "mute" in record.message


def test_alerts_are_reported_in_the_summary(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _main(tmp_path / "r", "submit", "7", "--all", "-Dpartition=p", "-Daccount=a")
    assert "alerts off (muted): 2 rehearsals" in capsys.readouterr().out


def test_local_mutes_only_when_asked(world: Cluster, tmp_path: Path) -> None:
    assert _main(tmp_path / "r", "local", "old") == 0
    assert world.muted_at_submit == [False]
    assert _main(tmp_path / "r", "local", "old", "--no-alerts") == 0
    assert world.muted_at_submit == [False, True]


def test_check_asks_after_the_hook_jobs_too_and_shows_the_node(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """postprocess's check.py wants the hook's states in the sacct file; only tasks.json has ids."""
    root = tmp_path / "r"
    _main(root, "submit", "7", "-Dpartition=p", "-Daccount=a")
    tasks_path = root / "7" / "pr" / "feature" / "experiments" / "1" / "tasks.json"
    data = json.loads(tasks_path.read_text())
    data["postprocess_runs"] = [{"job_id": "999"}]  # recorded when the hook is queued
    tasks_path.write_text(json.dumps(data))

    world.sacct = "555_0|COMPLETED|0:0|0:0|00:00:10|cmp1\n"
    assert _main(root, "check", "7") == rehearse.EXIT_NOT_YET  # the hook is not in sacct yet
    assert "999" in capsys.readouterr().out
    world.sacct += "999|RUNNING|0:0|0:0|00:00:10|cmp2\n"
    assert _main(root, "check", "7") == rehearse.EXIT_NOT_YET

    world.sacct = world.sacct.replace("RUNNING", "COMPLETED")
    assert _main(root, "check", "7") == 0
    assert any(c[:6] == ["sacct", "-X", "-P", "-j", "555,999", "-o"] for c in world.calls)
    assert "COMPLETED 00:00:10 on cmp1; COMPLETED 00:00:10 on cmp2" in capsys.readouterr().out
    # check.py's file keeps the five fields it was promised, hook included.
    sacct_txt = (root / "7" / "pr" / "feature" / "sacct.txt").read_text().splitlines()
    assert sacct_txt == [
        "JobID|State|ExitCode|DerivedExitCode|Elapsed",
        "555_0|COMPLETED|0:0|0:0|00:00:10",
        "999|COMPLETED|0:0|0:0|00:00:10",
    ]


def test_check_shows_every_line_check_py_printed(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    _main(root, "submit", "7", "-Dpartition=p", "-Daccount=a")
    (root / "7" / "pr" / "feature" / "check.py").write_text(
        "print('found two things')\nprint('PROBLEM: one')\nprint('PROBLEM: two')\n"
    )
    world.sacct = "555_0|COMPLETED|0:0|0:0|00:00:10\n"
    assert _main(root, "check", "7") == 0
    assert "found two things / PROBLEM: one / PROBLEM: two" in capsys.readouterr().out


def test_the_table_shows_a_nonzero_exit_code(
    world: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    _main(root, "submit", "7", "-Dpartition=p", "-Daccount=a")
    world.sacct = "555_0|FAILED|0:53|0:0|00:00:30|cmp231\n"
    _main(root, "check", "7")
    assert "FAILED 00:00:30 (0:53) on cmp231" in capsys.readouterr().out
