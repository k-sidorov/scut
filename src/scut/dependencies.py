"""Declared dependencies: fingerprinted at ``build``, checked before anything runs.

A campaign's command rarely names everything it runs.  ``main.py`` calls
``minizinc``, and ``minizinc`` finds the solver through its own registry; a
campaign once ran against a solver build other than the one intended, and
nothing in scut could have noticed, because nothing in the config said which
build that was.  So a dependency is **declared**, in ``[dependency.<name>]``,
and scut never guesses one from ``PATH``: a guess would be unreliable, and
hard to review.

Each kind of fingerprint answers one question, and a declaration combines the
ones it needs:

* ``git`` -- *is the source the same?*  ``build`` records the full hash of the
  commit checked out, and from then on the campaign is pinned to that hash:
  what is checked is the **content of the work tree**, as its difference from
  that commit (tracked changes, plus untracked files that are not ignored).  A
  clean tree has none; a checkout of another commit, or an edit, makes one.
  Content rather than ``HEAD``, because content is what runs: a script-based
  dependency (a Python project run with ``uv run``) is its work tree.
* ``file`` -- *are these bytes the same?*  The sha256 of one file, typically a
  compiled binary: a commit does not prove that the binary was rebuilt from it.
* ``command`` -- *does this probe still say the same?*  The sha256 of an argv's
  stdout.  It identifies exactly what the output identifies and no more, so it
  is for what is *chosen* at run time rather than stored in one place:
  ``minizinc --solvers-json`` says which solver configurations are registered
  and where their executables are, not what those executables contain; pair
  it with ``file`` on the executable.  It runs where ``build`` and ``submit``
  run, never on a compute node.

``build`` (`record`) refuses a tree that is not at the commit named by
``expect``, and a dirty work tree unless given ``--allow-dirty``, since no
commit reproduces it.  The two are independent: a tree at its ``expect`` with
changes on top builds with ``--allow-dirty`` like any other.  ``submit``
(both runners, and an ``--at`` timer when it is set and when it fires) and
``build --extend`` (`changes`) fingerprint again and refuse on any
difference.  There is no override: a rebuild is cheap and never overwrites,
and one campaign should mean one set of dependencies.  Every check reports
every dependency at fault, not only the first.

`inspect` says what `record` would find, early: the build form calls it as
values are typed.  It applies the same rules but records nothing, and skips
what is slow or has effects: it hashes nothing and runs no ``command``.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from loguru import logger

from .config import Refusal, ScutError
from .model import DependencyRecord, DependencySpec, GitFingerprint, TasksFile

#: Every path in the repository, from wherever in it `git -C` points.
WHOLE_REPO = ":/"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _last_line(stderr: bytes) -> str:
    """The line of a tool's stderr that usually says why, for a one-line error."""
    lines = stderr.decode(errors="replace").strip().splitlines()
    return f": {lines[-1]}" if lines else ""


def _git(name: str, path: str, *argv: str, what: str | None = None) -> bytes:
    """stdout of ``git -C path argv...``.  An error says `what` went wrong (by
    default, which git command failed), followed by git's own reason."""
    try:
        done = subprocess.run(["git", "-C", path, *argv], capture_output=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"[dependency.{name}]: git is not on PATH") from None
    if done.returncode != 0:
        what = what or f"`git {' '.join(argv)}` failed in {path}"
        raise ScutError(f"[dependency.{name}].git: {what}{_last_line(done.stderr)}")
    return done.stdout


def _difference_from(name: str, path: str, commit: str) -> bytes:
    """The work tree's difference from `commit`, as bytes; empty when it has none.

    The tracked part is ``git diff <commit>``, which compares the files on
    disk with that commit, whatever ``HEAD`` is now.  Untracked files that are
    not ignored are added by name and content, since a script imports them as
    readily as a tracked one; ignored ones (build output) are not.
    """
    tracked = _git(name, path, "diff", "--binary", commit, "--", WHOLE_REPO)
    listed = _git(name, path, "ls-files", "-z", "--others", "--exclude-standard", "--", WHOLE_REPO)
    untracked = b"".join(
        rel + b"\0" + _sha256(_content(Path(path) / os.fsdecode(rel))).encode() + b"\n"
        for rel in sorted(listed.split(b"\0"))
        if rel
    )
    return tracked + untracked


def _differing_paths(name: str, path: str, commit: str, shown: int = 3) -> str:
    """The files in which the work tree differs from `commit`, for a message:
    `` (in a, b, c and 4 more)``.  The hash says *that* it differs; this, where."""
    tracked = _git(name, path, "diff", "--name-only", "-z", commit, "--", WHOLE_REPO)
    untracked = _git(
        name, path, "ls-files", "-z", "--others", "--exclude-standard", "--", WHOLE_REPO
    )
    paths = sorted({os.fsdecode(r) for r in (tracked + untracked).split(b"\0") if r})
    if not paths:
        return ""
    more = f" and {len(paths) - shown} more" if len(paths) > shown else ""
    return f" (in {', '.join(paths[:shown])}{more})"


def _content(p: Path) -> bytes:
    """What git would store for an untracked file: a symlink is its target, not
    the file it points to (which may not exist)."""
    return os.fsencode(p.readlink()) if p.is_symlink() else p.read_bytes()


def _fingerprint_git(name: str, path: str, pinned: str | None = None) -> GitFingerprint:
    """The work tree at `path`: the commit checked out, and its difference from
    `pinned` (by default, from that same commit)."""
    commit, describe = _head(name, path)
    difference = _difference_from(name, path, pinned or commit)
    fp: GitFingerprint = {
        "path": path,
        "commit": commit,
        "describe": describe,
        "dirty": bool(difference),
    }
    if difference:
        fp["diff_sha256"] = _sha256(difference)
    return fp


def _head(name: str, path: str) -> tuple[str, str]:
    """-> (the full hash of the commit checked out at `path`, its ``git describe``)."""
    if not Path(path).is_dir():
        raise ScutError(f"[dependency.{name}].git: {path} is not a directory")
    # Say "not a git work tree", but keep git's reason: it is not always that
    # there is no repository.  A repository owned by another user (a shared
    # checkout on a cluster) makes git refuse with "detected dubious ownership"
    # until it is listed with `git config --global --add safe.directory`.
    not_a_tree = f"{path} is not a git work tree"
    if _git(name, path, "rev-parse", "--is-inside-work-tree", what=not_a_tree).strip() != b"true":
        raise ScutError(f"[dependency.{name}].git: {not_a_tree}")
    commit = _git(name, path, "rev-parse", "--verify", "HEAD").decode().strip()
    describe = _git(name, path, "describe", "--tags", "--always").decode().strip()
    return commit, describe


def _fingerprint_file(name: str, path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise ScutError(f"[dependency.{name}].file: {path} does not exist or is not a file")
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _fingerprint_command(name: str, argv: list[str]) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"[dependency.{name}].command: {argv[0]} not found") from None
    if done.returncode != 0:
        raise ScutError(
            f"[dependency.{name}].command: `{' '.join(argv)}` exited {done.returncode}"
            + _last_line(done.stderr)
        )
    return _sha256(done.stdout)


def _absolute(path: str) -> str:
    """Absolute, so that ``submit`` from another directory checks the same thing.
    Not resolved: a symlink that is repointed must count as a change."""
    return str(Path(path).absolute())


def fingerprint(name: str, spec: DependencySpec, *, pinned: str | None = None) -> DependencyRecord:
    """Fingerprint one dependency now; with `pinned`, its work tree is compared
    with that commit instead of the one checked out.  Raises `ScutError` if
    there is nothing to record."""
    rec: DependencyRecord = {}
    if spec.git is not None:
        rec["git"] = _fingerprint_git(name, _absolute(spec.git), pinned)
        if spec.expect is not None:
            rec["git"]["expect"] = spec.expect
    if spec.file is not None:
        path = _absolute(spec.file)
        rec["file"] = {"path": path, "sha256": _fingerprint_file(name, path)}
    if spec.command is not None:
        rec["command"] = {"argv": spec.command, "sha256": _fingerprint_command(name, spec.command)}
    return rec


def _refusal(
    name: str, spec: DependencySpec, git: GitFingerprint, *, allow_dirty: bool
) -> tuple[str, str] | None:
    """Why `build` must not pin this work tree, and what to do instead; or None."""
    path, where = git["path"], f"[dependency.{name}]"
    # `expect` is about which commit; dirt is a separate question, with the same
    # answer either way.  A throwaway "v1 plus my edits" is a legitimate thing to
    # run: --allow-dirty records that, and later checks still hold it fixed.
    if spec.expect is not None:
        try:
            expected = _git(name, path, "rev-parse", "--verify", f"{spec.expect}^{{commit}}")
        except ScutError:
            return (
                f"{where}.expect = {spec.expect!r} names no commit in {path}",
                f"fetch it into {path}, or correct the pin",
            )
        if expected.decode().strip() != git["commit"]:
            return (
                f"{where}: {path} is at {git['describe']} ({git['commit'][:12]}), "
                f"but expect = {spec.expect!r} is {expected.decode()[:12]}",
                f"check out {spec.expect} in {path} (and rebuild what is built from it), "
                f"or change the `expect`",
            )
    if git["dirty"] and not allow_dirty:
        return (
            f"{where}: {path} differs from its commit {git['describe']} "
            f"({git['commit'][:12]}){_differing_paths(name, path, git['commit'])}, "
            f"so no commit reproduces this campaign",
            f"commit or stash the changes in {path}, and remove or ignore its untracked "
            f"files (.git/info/exclude ignores them in this checkout only); or, if the "
            f"campaign need not be reproducible, pass --allow-dirty",
        )
    return None


def record(
    specs: dict[str, DependencySpec], *, allow_dirty: bool = False
) -> dict[str, DependencyRecord]:
    """At ``build``: fingerprint every dependency, pinning each work tree to the
    commit checked out.  Every dependency at fault is reported, in one error."""
    records: dict[str, DependencyRecord] = {}
    errors: list[str] = []
    refusals: list[tuple[str, str]] = []
    for name, spec in specs.items():
        try:
            rec = fingerprint(name, spec)
        except ScutError as e:
            errors.append(str(e))
            continue
        git = rec.get("git")
        refused = None if git is None else _refusal(name, spec, git, allow_dirty=allow_dirty)
        if refused is not None:
            refusals.append(refused)
            continue
        records[name] = rec
    if errors:
        # Nothing to record for some: an error, but it lists the refusals too,
        # so that one round of fixes is enough.
        raise ScutError("\n  ".join(["cannot fingerprint the dependencies:", *errors]))
    if refusals:
        raise Refusal(
            "\n  ".join(["not building against these dependencies:", *(m for m, _ in refusals)]),
            "; ".join(dict.fromkeys(r for _, r in refusals)),
        )
    # Only now, so that a refused build does not log what looks like a record.
    for name, rec in records.items():
        git = rec.get("git")
        if git is not None and git["dirty"]:
            logger.warning(
                f"[dependency.{name}]: building against a DIRTY work tree, {git['path']} "
                f"(--allow-dirty). No commit reproduces this campaign: scut keeps a hash "
                f"of the changes, which can tell that they changed, not what they were"
            )
        logger.info(f"dependency {name}: {summary(rec)}")
    return records


def declared(rec: DependencyRecord) -> DependencySpec:
    """The declaration a record was made from, with its paths made absolute."""
    git, file, command = rec.get("git"), rec.get("file"), rec.get("command")
    return DependencySpec(
        git=git["path"] if git else None,
        file=file["path"] if file else None,
        command=command["argv"] if command else None,
        expect=git.get("expect") if git else None,
    )


def as_declared(spec: DependencySpec) -> DependencySpec:
    """`spec` with its paths made absolute, to compare with `declared`."""
    return DependencySpec(
        git=_absolute(spec.git) if spec.git is not None else None,
        file=_absolute(spec.file) if spec.file is not None else None,
        command=spec.command,
        expect=spec.expect,
    )


def _differences(name: str, old: DependencyRecord, new: DependencyRecord) -> list[str]:
    found = []
    og, ng = old.get("git"), new.get("git")
    # Both differences are from the recorded commit, so equal means the same content.
    if og and ng and og.get("diff_sha256") != ng.get("diff_sha256"):
        found.append(
            f"{name}: {og['path']} differs from what it was at build, "
            f"{og['describe']} ({og['commit'][:12]})"
            + (" with uncommitted changes" if og["dirty"] else "")
            + _differing_paths(name, og["path"], og["commit"])
            + (
                f"; HEAD is now {ng['describe']} ({ng['commit'][:12]})"
                if ng["commit"] != og["commit"]
                else ""
            )
        )
    of, nf = old.get("file"), new.get("file")
    if of and nf and of["sha256"] != nf["sha256"]:
        found.append(
            f"{name}: {of['path']} had sha256 {of['sha256'][:12]}, now {nf['sha256'][:12]}"
        )
    oc, nc = old.get("command"), new.get("command")
    if oc and nc and oc["sha256"] != nc["sha256"]:
        found.append(
            f"{name}: the output of `{' '.join(oc['argv'])}` had sha256 "
            f"{oc['sha256'][:12]}, now {nc['sha256'][:12]}"
        )
    return found


def changes(recorded: dict[str, DependencyRecord]) -> list[str]:
    """Fingerprint the recorded dependencies again; -> one line per difference.

    A dependency that cannot be fingerprinted any more (a deleted binary, a
    command that now fails) is a difference too, not an error: the campaign
    would run against something other than the record either way.
    """
    found = []
    for name, old in recorded.items():
        git = old.get("git")
        try:
            new = fingerprint(name, declared(old), pinned=git["commit"] if git else None)
        except ScutError as e:
            found.append(f"{name}: {e}")
            continue
        found.extend(_differences(name, old, new))
    return found


def check(data: TasksFile, tasks_path: Path) -> None:
    """Before anything of `data` runs: refuse if a dependency changed since ``build``.

    A ``tasks.json`` from before dependencies were recorded has none, and passes.
    """
    found = changes(data.get("dependencies", {}))
    if found:
        raise Refusal(
            f"{tasks_path} was built against other dependencies than are here now:\n  "
            + "\n  ".join(found),
            "restore the recorded version, or `scut build` a new campaign",
        )


def summary(rec: DependencyRecord) -> str:
    """One line for ``scut plan`` and the build log: what each kind recorded."""
    parts = []
    git = rec.get("git")
    if git:
        parts.append(
            f"commit {git['commit'][:12]} ({git['describe']})"
            + (" DIRTY, allowed by --allow-dirty" if git["dirty"] else "")
            + (f", expected {git['expect']}" if "expect" in git else "")
        )
    if "file" in rec:
        parts.append(f"file sha256 {rec['file']['sha256'][:12]}")
    if "command" in rec:
        parts.append(f"command output sha256 {rec['command']['sha256'][:12]}")
    return ", ".join(parts)


@dataclass(frozen=True, slots=True)
class Note:
    """One finding of `inspect`.  ``error``: `record` would refuse or fail on
    it.  ``warning``: it would build, but probably not as meant."""

    level: Literal["ok", "warning", "error"]
    text: str


def inspect(name: str, spec: DependencySpec, *, allow_dirty: bool) -> list[Note]:
    """What `record` would find for this dependency, said before the build; see the
    module docstring for what it leaves out."""
    notes: list[Note] = []
    head: list[Note] = []
    if spec.git is not None:
        found = _inspect_git(name, _absolute(spec.git), spec.expect, allow_dirty=allow_dirty)
        # Where the tree is goes last, where a narrow screen cuts it: it is the
        # longest note, and the least urgent.
        notes += found[:-1] if found[-1].level == "ok" else found
        head = found[-1:] if found[-1].level == "ok" else []
    if spec.file is not None:
        notes.append(_inspect_executable(_absolute(spec.file), "file"))
    if spec.command is not None:
        where = shutil.which(spec.command[0])
        notes.append(
            Note("ok", f"{spec.command[0]} -> {where}")
            if where
            else Note("error", f"command: {spec.command[0]} not found on PATH")
        )
    return [*notes, *head]


def _inspect_executable(path: str, key: str) -> Note:
    """A `file` must exist (`record` hashes it); one that cannot be executed is
    worth a warning, since a pinned binary is usually there to be run."""
    p = Path(path)
    if not p.is_file():
        return Note("error", f"{key}: {path} does not exist or is not a file")
    if not os.access(p, os.X_OK):
        return Note("warning", f"{key}: {path} is not executable (fine if it is not a program)")
    return Note("ok", f"{p.name} is executable")


def _inspect_git(name: str, path: str, expect: str | None, *, allow_dirty: bool) -> list[Note]:
    """The work tree: whether it is at `expect`, whether it is dirty, by
    `record`'s rules (`_refusal`); and last, where it is (branch, commit, subject).
    A single error if it is not a work tree at all."""
    try:
        commit, describe = _head(name, path)
    except ScutError as e:
        return [Note("error", _unprefixed(name, str(e)))]
    # Dirt is judged below, by `_differing_paths`; `_refusal` is asked about `expect` only.
    fp: GitFingerprint = {"path": path, "commit": commit, "describe": describe, "dirty": False}
    branch = _git(name, path, "branch", "--show-current").decode().strip() or "detached"
    subject = _git(name, path, "log", "-1", "--format=%s").decode().strip()
    # `describe` only when it says more than the hash: a tag, and how far past it.
    tag = "" if commit.startswith(describe) else f" ({describe})"
    # Last; see `inspect`.
    head = Note("ok", f"{branch} @ {commit[:12]}{tag} \u201c{subject}\u201d")
    notes = []
    if expect is not None:
        refused = _refusal(name, DependencySpec(None, None, None, expect), fp, allow_dirty=True)
        notes.append(
            Note("error", f"{_unprefixed(name, refused[0])}; the build will refuse")
            if refused
            else Note("ok", "at its expect")
        )
    where = _differing_paths(name, path, fp["commit"])
    if not where:
        notes.append(Note("ok", "clean"))
    elif allow_dirty:
        notes.append(
            Note("warning", f"dirty{where}: --allow-dirty builds it, but no commit reproduces it")
        )
    else:
        notes.append(
            Note(
                "error",
                f"dirty{where}: the build will refuse; commit or stash, or pass --allow-dirty",
            )
        )
    return [*notes, head]


def _unprefixed(name: str, message: str) -> str:
    """`message` without its leading ``[dependency.<name>]``: the form shows it
    under that name already.  ``.git: x`` becomes ``git: x``."""
    return message.removeprefix(f"[dependency.{name}]").lstrip(".: ")
