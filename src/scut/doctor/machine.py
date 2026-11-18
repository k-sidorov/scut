"""The machine `scut doctor` examines: its commands, each run once, and what came of each.

A command can answer, fail, or not answer in time, and the queries treat the
three differently (a failure's first line of stderr is worth showing, a timeout
has none), so its outcome is one of three types rather than one with optional
fields: `Answer`, `Failure` or `Timeout`.

`Machine.run` remembers each outcome.  Several queries read the same output
(the QOS table decides the submit quota and is listed in full), and the rule
is that each command runs once: asking twice costs a busy controller twice.
Remembering it here makes that hold whichever queries ask, in whatever order.

What it remembers is also written out, raw, with ``scut doctor --json``
(`Machine.transcript`): what each command printed, before any parsing.  A
report from a cluster nobody here has an account on is then also the test
data for it, as Slurm printed it rather than as someone imagined it, and
`Machine.replaying` runs the doctor on it again without running anything.
"""

from __future__ import annotations

import getpass
import grp
import os
import subprocess
from dataclasses import dataclass, field
from typing import Any

#: Seconds any one command may take.  Generous for a busy controller, short
#: enough that a hung one does not hang the report.
TIMEOUT = 20


@dataclass(frozen=True, slots=True)
class Answer:
    """The command exited 0, and printed this."""

    stdout: str

    def text(self) -> str:
        return self.stdout

    def to_json(self) -> dict[str, object]:
        return {"outcome": "answer", "stdout": self.stdout}


@dataclass(frozen=True, slots=True)
class Failure:
    """The command could not be started, or exited non-zero."""

    #: Its name (``argv[0]``).
    command: str
    #: What it said on stderr; for one that never started, the system's reason.
    message: str
    #: Its exit status; None if it never started (not installed, not executable).
    return_code: int | None

    def text(self) -> str:
        """What it printed that can be parsed: nothing."""
        return ""

    def to_json(self) -> dict[str, object]:
        return {"outcome": "failure", "message": self.message, "return_code": self.return_code}

    def why(self) -> str:
        if self.return_code is None:
            return f"`{self.command}` could not be run: {self.message}"
        first = (self.message.strip().splitlines() or ["no message"])[0]
        return f"`{self.command}` exited {self.return_code}: {first}"


@dataclass(frozen=True, slots=True)
class Timeout:
    """The command did not answer within `seconds`, and was killed."""

    command: str
    seconds: int

    def text(self) -> str:
        """What it printed that can be parsed: nothing."""
        return ""

    def to_json(self) -> dict[str, object]:
        return {"outcome": "timeout", "seconds": self.seconds}

    def why(self) -> str:
        return f"`{self.command}` did not answer within {self.seconds} s"


Outcome = Answer | Failure | Timeout


def outcome_from_json(argv: list[str], data: dict[str, Any]) -> Outcome:
    """An outcome as `Machine.transcript` wrote it."""
    match data.get("outcome"):
        case "answer":
            return Answer(str(data.get("stdout", "")))
        case "timeout":
            return Timeout(argv[0], int(data.get("seconds", TIMEOUT)))
        case _:
            code = data.get("return_code")
            return Failure(
                argv[0], str(data.get("message", "")), code if isinstance(code, int) else None
            )


#: An outcome with nothing to read, only a reason (`why`).
Unanswered = Failure | Timeout


def run(argv: list[str], timeout: int = TIMEOUT) -> Outcome:
    """Run one query command; never raises."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return Timeout(argv[0], timeout)
    except OSError as e:  # not installed, not executable, ...
        return Failure(argv[0], e.strerror or str(e), None)
    if r.returncode != 0:
        return Failure(argv[0], r.stderr, r.returncode)
    return Answer(r.stdout)


def user_groups() -> frozenset[str]:
    """This process's groups, by name; one without a name is left out."""
    names = set()
    for gid in os.getgroups():
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    return frozenset(names)


@dataclass(frozen=True)
class Machine:
    """This machine, as the queries see it: who is asking, and its commands' answers."""

    #: The user the Slurm accounts are looked up for.
    user: str = field(default_factory=getpass.getuser)
    #: The user's Unix groups, which a partition's ``AllowGroups`` names.
    groups: frozenset[str] = field(default_factory=user_groups)
    #: Each command's outcome, by argv, once run.  A frozen dataclass may still
    #: fill a dict it holds; what it may not do is rebind the field.
    _outcomes: dict[tuple[str, ...], Outcome] = field(default_factory=dict, repr=False)

    #: Only what `_outcomes` holds is known: a command not in it is not run
    #: but fails, as on a machine without it (`replaying`).
    _replay: bool = field(default=False, repr=False)

    def run(self, argv: list[str]) -> Outcome:
        """`run(argv)`, the first time it is asked; what it gave, after that."""
        key = tuple(argv)
        if key not in self._outcomes:
            if self._replay:
                return Failure(argv[0], "not in the recorded output", None)
            self._outcomes[key] = run(argv)
        return self._outcomes[key]

    def transcript(self) -> dict[str, object]:
        """Every command run so far and what came of it, raw, in the order
        they ran; with the user, whom several of them name."""
        return {
            "user": self.user,
            "commands": [{"argv": list(k), **o.to_json()} for k, o in self._outcomes.items()],
        }

    @classmethod
    def replaying(cls, transcript: dict[str, Any]) -> Machine:
        """A machine that answers as the one `transcript` was taken on, and
        runs nothing: for tests, and for reading a report from elsewhere again."""
        outcomes = {
            tuple(c["argv"]): outcome_from_json(c["argv"], c) for c in transcript["commands"]
        }
        return cls(user=transcript["user"], _outcomes=outcomes, _replay=True)
