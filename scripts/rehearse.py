"""Run a PR's Slurm rehearsals in isolation, and check them later (#65).

A maintainer-side tool, run from a checkout (on the cluster's login node)::

    uv run scripts/rehearse.py submit 65 -Dpartition=compute-p2 -Daccount=research-x
    uv run scripts/rehearse.py check 65 [--comment]
    uv run scripts/rehearse.py clean 65
    uv run scripts/rehearse.py local time-limit        # for a PR's author

CONTRIBUTING.md ("Rehearsals on a real cluster") says what a rehearsal is and
why it is run apart from your own scut and campaigns; this script does the
twelve commands that take.  Each subcommand does its work and exits: no
daemon, no polling, one ``sacct`` (or ``squeue``) call per invocation.

Everything of a run lives under ``~/scut-rehearsals/<ref>/``::

    <side>/venv/                scut installed from that side's commit; made once
    <side>/commit               the commit it was installed from
    <side>/state/               XDG_STATE_HOME: alert store and registry of the side's scut
    <side>/<slug>/              the rehearsal's files, copied from the PR's commit
    <side>/<slug>/venv          a symlink to ../venv: abort's config runs ``${here}/venv/bin/scut``
    <side>/<slug>/rehearsal.json   one file per submission: what was submitted, and the job ids

``<side>`` is ``pr`` (the PR's head) and, with ``--against``, ``against``: the
PR's own rehearsal run against the other ref's scut, which is how a rehearsal
is shown to fail on master.

What it never does, by design: touch your installed scut or its state (only
the per-side venvs and ``XDG_STATE_HOME`` are used), run anything through a
shell, or cancel a job.  Stdlib only; plain ``python3`` >= 3.9 on PATH for the
wrapper, as ``scut build`` asks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home() / "scut-rehearsals"

#: Exit status of ``check`` when a job is still queued or running: "check again later".
EXIT_NOT_YET = 3

#: Slurm's job states in which a job has ended, from the "JOB STATE CODES"
#: section of https://slurm.schedmd.com/sacct.html (read 2026-12-19; the site
#: documents the newest release).  The page also names PENDING, RUNNING,
#: REQUEUED, RESIZING and SUSPENDED, which are not ended.  Anything else
#: (a state this list lacks, an empty answer) counts as not ended: it is
#: never guessed to be.  sacct appends detail to some ("CANCELLED by 1000"),
#: so only the first word is compared.
ENDED_STATES = frozenset(
    {
        "BOOT_FAIL",
        "CANCELLED",
        "COMPLETED",
        "DEADLINE",
        "FAILED",
        "NODE_FAIL",
        "OUT_OF_MEMORY",
        "PREEMPTED",
        "REVOKED",
        "TIMEOUT",
    }
)

SACCT_FIELDS = (
    "JobID,State,ExitCode,DerivedExitCode,Elapsed"  # what CONTRIBUTING.md promises check.py
)
#: What is asked of sacct: the five fields above, and where the job ran, which is for the table
#: (a failure on one node type is worth seeing); check.py's file keeps the five it was promised.
SACCT_QUERY = SACCT_FIELDS + ",NodeList"
CHECK_TIMEOUT_S = 120
SACCT_ATTEMPTS = 3


class RehearseError(Exception):
    """One line that says what went wrong and what to do; ``main`` prints it."""


def run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Every subprocess goes through here (argv list, no shell): tests fake this one place."""
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_ok(
    argv: list[str],
    what: str,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> str:
    """Run, return stdout, or raise with stderr: for the commands that must work."""
    r = run(argv, cwd=cwd, env=env, input_text=input_text)
    if r.returncode != 0:
        raise RehearseError(
            f"{what} failed ({argv[0]} exit {r.returncode}): {r.stderr.strip()[-400:]}"
        )
    return r.stdout


# ---------------------------------------------------------------- records


@dataclass(frozen=True)
class Record:
    """One submission: ``<side>/<slug>/rehearsal.json``."""

    commit: str
    side: str  #: ``pr`` or ``against``
    slug: str
    #: ``submitted``; ``refused`` (the build was refused: the master-side
    #: result CONTRIBUTING.md accepts); ``failed`` (the build or submit broke).
    state: str
    job_ids: list[str]  #: Slurm array ids, from tasks.json
    campaign_dir: str  #: the directory holding tasks.json, as ``check.py`` is given
    message: str  #: why, for the two states that need one

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Record:
        d = json.loads(text)
        return cls(
            commit=d["commit"],
            side=d["side"],
            slug=d["slug"],
            state=d["state"],
            job_ids=list(d.get("job_ids", [])),
            campaign_dir=d.get("campaign_dir", ""),
            message=d.get("message", ""),
        )


def write_atomically(path: Path, text: str) -> None:
    """Whole or not at all, as scut publishes its own files."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def load_records(root: Path) -> list[Record]:
    return [Record.from_json(p.read_text()) for p in sorted(root.glob("*/*/rehearsal.json"))]


def ref_dirname(ref: str) -> str:
    """A PR number stays itself; a tag or branch loses its slashes."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", ref)


def is_pr(ref: str) -> bool:
    return ref.isdigit()


# ---------------------------------------------------------------- git


def git(*args: str) -> str:
    return run_ok(["git", "-C", str(REPO), *args], "git " + " ".join(args[:2])).strip()


def resolve(ref: str) -> str:
    """A commit id: a PR number via ``ls-remote`` (no ``gh`` needed), else ``rev-parse``."""
    if is_pr(ref):
        pull = f"refs/pull/{ref}/head"
        out = git("ls-remote", "origin", pull)
        if not out:
            raise RehearseError(f"origin has no {pull}: is {ref} a PR number of this repository?")
        # The commit must be in this checkout for `git show` and `git diff` below.
        git("fetch", "-q", "origin", pull)
        return out.split()[0]
    return git("rev-parse", "--verify", ref + "^{commit}")


def rehearsals_at(sha: str) -> list[str]:
    """Every rehearsal slug that exists at ``sha``."""
    names = git("ls-tree", "-r", "--name-only", sha, "--", "rehearsals/").splitlines()
    return sorted({n.split("/")[1] for n in names if n.count("/") >= 2})


def choose(sha: str, base: str, only: list[str], every: bool) -> list[str]:
    """The slugs to run: named, all, or those the PR adds or changes."""
    existing = rehearsals_at(sha)
    if every:
        chosen = existing
    elif only:
        missing = [s for s in only if s not in existing]
        if missing:
            raise RehearseError(
                f"no rehearsal {', '.join(missing)} at {sha[:9]}; have: {', '.join(existing)}"
            )
        chosen = sorted(set(only))
    else:
        merge_base = git("merge-base", base, sha)
        changed = git(
            "diff", "--name-only", f"{merge_base}..{sha}", "--", "rehearsals/"
        ).splitlines()
        # A rehearsal the PR deletes is not at `sha`, so it drops out here.
        chosen = sorted({n.split("/")[1] for n in changed if n.count("/") >= 2} & set(existing))
    if not chosen:
        raise RehearseError(
            "no rehearsal to run: the PR adds or changes none; name one with --only, or use --all"
        )
    return chosen


def copy_rehearsal(sha: str, slug: str, dest: Path) -> None:
    """The rehearsal's files from ``sha``, not the working tree: the PR's own, on either side."""
    prefix = f"rehearsals/{slug}/"
    dest.mkdir(parents=True)
    for path in git("ls-tree", "-r", "--name-only", sha, "--", prefix).splitlines():
        target = dest / path[len(prefix) :]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            run_ok(["git", "-C", str(REPO), "show", f"{sha}:{path}"], f"git show {path}")
        )


# ---------------------------------------------------------------- submit


def check_python() -> None:
    """The wrapper runs under whatever ``python3`` is on PATH, so it must be new enough."""
    if shutil.which("python3") is None:
        raise RehearseError(
            "no python3 on PATH; the wrapper needs >= 3.9 "
            "(on DelftBlue: module load 2026 cpu python)"
        )
    out = run_ok(["python3", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], "python3")
    major, minor = (int(x) for x in out.strip().split("."))
    if (major, minor) < (3, 9):
        raise RehearseError(
            f"python3 on PATH is {major}.{minor}, the wrapper needs >= 3.9 "
            "(on DelftBlue: module load 2026 cpu python)"
        )


def pip_url(origin: str, sha: str) -> str:
    """``git+<url>@<sha>`` for uv.  A remote written the scp way (``git@host:owner/repo.git``)
    is not a URL, and uv refuses ``git+git@host:...``: it must be ``ssh://git@host/owner/repo.git``."""
    scp = re.fullmatch(r"(?P<user>[^/@:]+@)?(?P<host>[^/:]+):(?P<path>[^/].*)", origin)
    if "://" not in origin and scp:
        origin = f"ssh://{scp['user'] or ''}{scp['host']}/{scp['path']}"
    return f"git+{origin}@{sha}"


def prepare_venv(side_dir: Path, sha: str, origin: str) -> Path:
    """Install scut at ``sha`` once.  A venv at another commit is refused, never reinstalled:
    a queued job checks the scut that submitted it, and reinstalling would halt it."""
    venv, marker = side_dir / "venv", side_dir / "commit"
    if venv.exists():
        have = marker.read_text().strip() if marker.exists() else "an unknown commit"
        if have != sha:
            raise RehearseError(
                f"{venv} is scut at {have[:9]}, not {sha[:9]}; `clean` it first "
                "(only when nothing is queued)"
            )
        return venv
    side_dir.mkdir(parents=True, exist_ok=True)
    run_ok(["uv", "venv", str(venv)], "uv venv")
    run_ok(["uv", "pip", "install", "--python", str(venv), pip_url(origin, sha)], "uv pip install")
    marker.write_text(sha + "\n")
    return venv


def campaign_job_ids(tasks_json: Path) -> list[str]:
    """Array ids from tasks.json (no ``squeue`` parsing): a task's id is ``<array>_<n>``."""
    tasks = json.loads(tasks_json.read_text())["tasks"]
    return sorted({str(t["slurm_job_id"]).split("_")[0] for t in tasks if t.get("slurm_job_id")})


def alerts_wanted(flag: bool | None, rehearsals: int) -> bool:
    """Whether the rehearsal's campaigns may push alerts: as asked, else only for a single one.

    One rehearsal is worth hearing about (its campaign started, finished, halted); all of them
    at once is dozens of pushes and Slurm mails for one release check.
    """
    return flag if flag is not None else rehearsals == 1


def mute_failure(scut: list[str], tasks_json: Path, env: dict[str, str]) -> str | None:
    """Mute the campaign (`scut alerts mute`) -> why not, or None.

    A muted campaign still records its alerts, which some checks read (campaign-started), but
    pushes none and asks Slurm for no job mail.  It is done between build and submit, so that
    no job can alert before it holds.  The maintainer's alert config is never touched.
    """
    r = run([*scut, "alerts", "mute", str(tasks_json)], env=env)
    if r.returncode == 0:
        return None
    return (r.stderr.strip().splitlines() or ["no message"])[-1]


def submit_one(
    side: str, sha: str, slug: str, side_dir: Path, defines: list[str], *, alerts: bool
) -> Record:
    """Build and submit one rehearsal with the side's scut, and write its record."""
    here = side_dir / slug
    scut = str(side_dir / "venv" / "bin" / "scut")
    # sbatch passes the environment on, so the job's scut writes to the same private state.
    env = {**os.environ, "XDG_STATE_HOME": str(side_dir / "state")}
    # abort's config runs ${here}/venv/bin/scut, so each rehearsal dir sees its side's venv there.
    (here / "venv").symlink_to("../venv")

    def record(
        state: str, message: str = "", ids: list[str] | None = None, campaign: str = ""
    ) -> Record:
        rec = Record(sha, side, slug, state, ids or [], campaign, message)
        write_atomically(here / "rehearsal.json", rec.to_json())
        return rec

    build = run(
        [
            scut,
            "build",
            "sweep.toml",
            f"-Dhere={here}",
            *[f"-D{d}" for d in defines],
            "--no-input",
            "--json",
        ],
        cwd=here,
        env=env,
    )
    if build.returncode != 0:
        why = build.stderr.strip().splitlines()[-1:] or ["no message"]
        # On the against side a refusal is a result: the feature is not there yet.
        return record("refused" if side == "against" else "failed", "build: " + why[0])
    tasks_json = Path(json.loads(build.stdout)["tasks_path"])
    if not alerts and (why := mute_failure([scut], tasks_json, env)):
        # Not submitted: a noisy campaign is what the maintainer asked not to have.
        return record("failed", f"mute: {why} (this scut cannot mute; pass --alerts to go on)")
    sub = run([scut, "submit", str(tasks_json)], cwd=here, env=env)
    if sub.returncode != 0:
        why = sub.stderr.strip().splitlines()[-1:] or ["no message"]
        return record("failed", "submit: " + why[0])
    ids = campaign_job_ids(tasks_json)
    if not ids:
        return record("failed", "submit: tasks.json has no slurm_job_id afterwards")
    return record("submitted", "", ids, str(tasks_json.parent))


def cmd_submit(args: argparse.Namespace) -> int:
    sha = resolve(args.ref)
    against = resolve(args.against) if args.against else None
    slugs = choose(sha, against or "origin/master", args.only, args.all)
    root = args.root / ref_dirname(args.ref)
    sides = [("pr", sha)] + ([("against", against)] if against else [])
    alerts = alerts_wanted(args.alerts, len(slugs))

    for side, _ in sides:
        for slug in slugs:
            if (root / side / slug / "rehearsal.json").exists():
                raise RehearseError(
                    f"{root / side / slug} was already submitted; `clean {args.ref}` it first"
                )
    check_python()
    origin = git("remote", "get-url", "origin")
    for side, side_sha in sides:
        prepare_venv(root / side, side_sha, origin)

    records = []
    for side, _ in sides:
        for slug in slugs:
            # Always the PR's rehearsal, so the against side runs it on the other ref's scut.
            copy_rehearsal(sha, slug, root / side / slug)
            records.append(
                submit_one(
                    side,
                    sha if side == "pr" else against or sha,
                    slug,
                    root / side,
                    args.define,
                    alerts=alerts,
                )
            )

    for rec in records:
        detail = (
            f"job {', '.join(rec.job_ids)}"
            if rec.state == "submitted"
            else f"{rec.state}: {rec.message}"
        )
        print(f"{rec.side:8} {rec.slug:24} {detail}")
    why = f"{len(slugs)} rehearsal{'s' * (len(slugs) != 1)}"
    print(f"\nalerts {'on' if alerts else 'off (muted)'}: {why}; --alerts / --no-alerts to change")
    print(f"When the jobs have left the queue:  uv run scripts/rehearse.py check {args.ref}")
    return 1 if any(r.state == "failed" for r in records) else 0


# ---------------------------------------------------------------- check


def sacct_rows(ids: list[str]) -> list[list[str]]:
    """One ``sacct`` call for all jobs, asked again if it fails (a node can miss the controller)."""
    argv = ["sacct", "-X", "-P", "-j", ",".join(ids), "-o", SACCT_QUERY]
    for attempt in range(1, SACCT_ATTEMPTS + 1):
        r = run(argv)
        if r.returncode == 0:
            return [line.split("|") for line in r.stdout.splitlines()[1:] if line]
        print(f"sacct attempt {attempt} exit {r.returncode}: {r.stderr.strip()}", file=sys.stderr)
        if attempt < SACCT_ATTEMPTS:
            time.sleep(2)
    raise RehearseError("sacct failed; look at its message above, and ask again later")


def all_job_ids(rec: Record) -> list[str]:
    """The campaign's array ids, and the end-of-campaign hook's job ids, which only
    tasks.json knows: a hook is queued, and replaced, by the campaign's own commands."""
    if rec.state != "submitted":
        return []
    try:
        runs = json.loads((Path(rec.campaign_dir) / "tasks.json").read_text())
    except (OSError, ValueError):
        return rec.job_ids
    hooks = [str(r["job_id"]) for r in runs.get("postprocess_runs", []) if r.get("job_id")]
    return rec.job_ids + [h for h in hooks if h not in rec.job_ids]


def rows_of(rec: Record, rows: list[list[str]]) -> list[list[str]]:
    ids = all_job_ids(rec)
    return [r for r in rows if len(r) >= 5 and r[0].split("_")[0] in ids]


def settled(rec: Record, rows: list[list[str]]) -> bool:
    """Every job of the rehearsal, a hook included, is in sacct and has ended."""
    lines = rows_of(rec, rows)
    known = {r[0].split("_")[0] for r in lines}
    return ended(lines) and set(all_job_ids(rec)) <= known


def ended(lines: list[list[str]]) -> bool:
    return bool(lines) and all(r[1].split()[0] in ENDED_STATES for r in lines)


@dataclass(frozen=True)
class Result:
    """One row of the table."""

    slug: str
    side: str
    sacct: str  #: the job's state and elapsed time
    found: str  #: check.py's line
    ok: bool  #: this side did what it should (see ``run_check``)


def job_summary(row: list[str]) -> str:
    """``STATE ELAPSED [(exit code)] [on NODE]`` for a sacct row.  The exit code (``code:signal``)
    is shown when it is not ``0:0``: it tells a launch failure (0:53), a signal (0:9) and a
    program's own failure (1:0) apart, which the state alone does not."""
    text = f"{row[1]} {row[4]}"
    if row[2] not in ("", "0:0"):
        text += f" ({row[2]})"
    if len(row) > 5 and row[5]:
        text += f" on {row[5]}"
    return text


def run_check(rec: Record, lines: list[list[str]], root: Path) -> Result:
    here = root / rec.side / rec.slug
    summary = "; ".join(job_summary(r) for r in lines)
    # The PR's side must pass; the other must not (a rehearsal that passes on master tests nothing).
    wants_pass = rec.side == "pr"
    if rec.state != "submitted":
        return Result(
            rec.slug,
            rec.side,
            "-",
            f"{rec.state}: {rec.message}",
            ok=rec.state == "refused" and not wants_pass,
        )
    sacct_file = here / "sacct.txt"
    sacct_file.write_text(
        SACCT_FIELDS.replace(",", "|") + "\n" + "\n".join("|".join(r[:5]) for r in lines) + "\n"
    )
    # Some checks read the alert store the job's scut wrote into (campaign-started), so they
    # need the XDG_STATE_HOME the side was submitted with, not the maintainer's own.
    env = {**os.environ, "XDG_STATE_HOME": str(root / rec.side / "state")}
    try:
        r = run(
            ["python3", "check.py", rec.campaign_dir, "sacct.txt"],
            cwd=here,
            env=env,
            timeout=CHECK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return Result(
            rec.slug, rec.side, summary, f"check.py took more than {CHECK_TIMEOUT_S} s", ok=False
        )
    # check.py prints one line; if it crashed instead, the last line of its stderr is the answer.
    said: list[str] = (
        r.stdout.strip().splitlines() or r.stderr.strip().splitlines() or ["no output"]
    )
    # All of it: a check that finds several problems prints a line each, after its summary.
    out = " / ".join(said)[:600]
    return Result(rec.slug, rec.side, summary, out, ok=(r.returncode == 0) == wants_pass)


def table(results: list[Result]) -> str:
    def cell(s: str) -> str:
        return s.replace("|", "\\|")

    lines = ["| rehearsal | side | sacct | check.py | verdict |", "|---|---|---|---|---|"]
    lines += [
        f"| {cell(r.slug)} | {r.side} | {cell(r.sacct)} | {cell(r.found)} "
        f"| {'ok' if r.ok else 'FAIL'} |"
        for r in results
    ]
    return "\n".join(lines)


def cmd_check(args: argparse.Namespace) -> int:
    root = args.root / ref_dirname(args.ref)
    records = load_records(root)
    if not records:
        raise RehearseError(f"nothing submitted under {root}")
    ids = sorted({i for r in records for i in all_job_ids(r)})
    rows = sacct_rows(ids) if ids else []
    waiting = [r for r in records if r.state == "submitted" and not settled(r, rows)]
    if waiting:
        for r in waiting:
            states = ", ".join(x[1] for x in rows_of(r, rows)) or "not in sacct yet"
            print(f"{r.side:8} {r.slug:24} job {', '.join(all_job_ids(r))}: {states}")
        print("\nNot all ended; check again later.")
        return EXIT_NOT_YET

    results = [run_check(r, rows_of(r, rows), root) for r in records]
    md = table(results)
    verdict = "PASS" if all(r.ok for r in results) else "FAIL"
    report = f"Rehearsal `{args.ref}` at {records[0].commit[:9]}: **{verdict}**\n\n{md}\n"
    print(report)
    if args.comment:
        post_comment(args.ref, report)
    return 0 if verdict == "PASS" else 1


def post_comment(ref: str, report: str) -> None:
    if not is_pr(ref):
        print(
            "--comment: only a PR number has a PR to comment on; the table is above.",
            file=sys.stderr,
        )
    elif shutil.which("gh") is None:
        print("--comment: no `gh` here; paste the table above on the PR.", file=sys.stderr)
    else:
        run_ok(["gh", "pr", "comment", ref, "--body-file", "-"], "gh pr comment", input_text=report)
        print(f"posted on PR {ref}", file=sys.stderr)


# ---------------------------------------------------------------- clean


def still_queued(ids: list[str]) -> list[str]:
    """What ``squeue`` lists for the jobs (by default pending, running and completing ones, per
    https://slurm.schedmd.com/squeue.html, read 2026-12-19).  Its page does not say what it does for
    a job the controller has forgotten, so a failure is not read as "nothing": the jobs are asked of
    ``sacct`` instead, and only ended ones let the directory go."""
    r = run(["squeue", "-h", "-j", ",".join(ids)])
    if r.returncode == 0:
        return [line for line in r.stdout.splitlines() if line.strip()]
    print(f"squeue exit {r.returncode}: {r.stderr.strip()}; asking sacct", file=sys.stderr)
    rows = sacct_rows(ids)
    open_jobs = [f"{r[0]} {r[1]}" for r in rows if r[1].split()[0] not in ENDED_STATES]
    known = {r[0].split("_")[0] for r in rows}
    unknown = [f"{i} (not in sacct)" for i in ids if i not in known]
    return open_jobs + unknown


def cmd_clean(args: argparse.Namespace) -> int:
    root = args.root / ref_dirname(args.ref)
    if not root.exists():
        raise RehearseError(f"{root} does not exist")
    ids = sorted({i for r in load_records(root) for i in all_job_ids(r)})
    queued = still_queued(ids) if ids else []
    if queued:
        print(
            "Still queued or running; nothing removed or cancelled (scancel by job id if you want):"
        )
        print("\n".join(queued))
        return 1
    shutil.rmtree(root)
    print(f"removed {root}")
    return 0


# ---------------------------------------------------------------- local


def cmd_local(args: argparse.Namespace) -> int:
    """This checkout's scut, `submit --local`, then check.py with no sacct file: for a PR's author.
    A rehearsal that is only about Slurm may fail here, and says so in its docstring."""
    if args.slug not in (
        existing := sorted(
            p.name
            for p in (REPO / "rehearsals").iterdir()
            if p.is_dir() and p.name != "__pycache__"
        )
    ):
        raise RehearseError(f"no rehearsal {args.slug}; have: {', '.join(existing)}")
    work = Path(tempfile.mkdtemp(prefix=f"rehearse-{args.slug}-"))
    here = work / args.slug
    shutil.copytree(
        REPO / "rehearsals" / args.slug, here, ignore=shutil.ignore_patterns("__pycache__")
    )
    # abort's config runs ${here}/venv/bin/scut; this is the venv the script itself runs in.
    (here / "venv").symlink_to(sys.prefix)
    env = {**os.environ, "XDG_STATE_HOME": str(work / "state")}
    scut = [sys.executable, "-m", "scut.cli"]
    defines = ["partition=local", "account=local", *args.define]
    build = run_ok(
        [
            *scut,
            "build",
            "sweep.toml",
            f"-Dhere={here}",
            *[f"-D{d}" for d in defines],
            "--no-input",
            "--json",
        ],
        "scut build",
        cwd=here,
        env=env,
    )
    tasks_json = Path(json.loads(build)["tasks_path"])
    if not alerts_wanted(args.alerts, 1) and (why := mute_failure(scut, tasks_json, env)):
        raise RehearseError(f"scut alerts mute failed: {why}")
    sub = run([*scut, "submit", "--local", str(tasks_json)], cwd=here, env=env)
    if sub.returncode != 0:
        print(sub.stderr.strip()[-600:], file=sys.stderr)
    r = run(
        [sys.executable, "check.py", str(tasks_json.parent)],
        cwd=here,
        env=env,
        timeout=CHECK_TIMEOUT_S,
    )
    print(r.stdout.strip() or r.stderr.strip())
    # A rehearsal's tasks may fail on purpose (a killed wrapper), so only check.py decides.
    if r.returncode == 0:
        shutil.rmtree(work)
    else:
        print(f"kept {work}", file=sys.stderr)
    return r.returncode


# ---------------------------------------------------------------- command line


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rehearse", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument(
        "--root", type=Path, default=HOME, help="where runs live (default ~/scut-rehearsals)"
    )
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("submit", help="build and submit a PR's rehearsals, each with its own scut")
    s.add_argument("ref", help="a PR number, or any git ref")
    s.add_argument("--against", metavar="REF", help="also run them with this ref's scut (master)")
    s.add_argument(
        "--only",
        nargs="+",
        default=[],
        metavar="SLUG",
        help="these rehearsals, not those the PR changes",
    )
    s.add_argument("--all", action="store_true", help="every rehearsal at that commit")
    s.add_argument(
        "-D",
        dest="define",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="passed to `scut build` (partition, account)",
    )
    s.add_argument(
        "--alerts",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="let the campaigns push alerts and mail (default: only when one rehearsal is run)",
    )
    s.set_defaults(func=cmd_submit)

    c = sub.add_parser(
        "check", help="once the jobs have ended: run check.py on each, print a table"
    )
    c.add_argument("ref")
    c.add_argument("--comment", action="store_true", help="post the table on the PR with gh")
    c.set_defaults(func=cmd_check)

    n = sub.add_parser("clean", help="remove a run's directory, if nothing of it is queued")
    n.add_argument("ref")
    n.set_defaults(func=cmd_clean)

    lo = sub.add_parser(
        "local", help="run one rehearsal here with this checkout's scut, `submit --local`"
    )
    lo.add_argument("slug")
    lo.add_argument("-D", dest="define", action="append", default=[], metavar="KEY=VALUE")
    lo.add_argument(
        "--alerts",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="let the campaigns push alerts and mail (default: on)",
    )
    lo.set_defaults(func=cmd_local)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RehearseError as e:
        print(f"rehearse: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
