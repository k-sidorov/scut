"""The shapes scut reads and writes, as types.

Two kinds, deliberately different, and the rule for choosing (AGENTS.md, Types):

* **A ``TypedDict``** is a JSON document whose format is a contract: it is read
  by code that is not this scut (``wrap.py`` on a compute node, an older or
  newer scut, a user's script), and its fields are changed in place as it
  goes.  That is ``tasks.json``: it round-trips through ``json`` with no
  conversion code, so a field this scut does not know survives, and ``status``,
  ``slurm_job_id``, ... are set where they change.  Fields that older files lack
  are ``NotRequired``, so those files stay readable; the golden test is the
  arbiter of the format.  Every ``TypedDict`` lives here, so the formats scut
  promises are in one file.
* **A frozen dataclass** is everything else: a value with behaviour (a method
  or property), one built in one place from untyped input, or one a function
  returns.  A parsed config is a tree of them; ``config.validate`` is the one
  place where the ``dict[str, Any]`` from ``tomllib`` becomes a `Config`, so
  everything downstream of it is typed.  A dataclass that is stored converts
  itself with ``to_json``/``from_json`` beside its definition, keeping fields
  it does not know (`alerts.Alert`, whose subject line is rendered by a method).

The quick test: if you would write a function that takes the value and
switches on one of its fields, the value wants a method, and so a dataclass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

#: ``aborted``: given up on by ``scut abort`` (`scut.abort`) before it finished; it never
#: goes back to ``pending``.  An older scut finds nothing pending in such a campaign.
TaskStatus = Literal["pending", "submitted", "done", "failed", "aborted"]

#: One level of a list factor (``seed = [1, 2]``), as TOML typed it.  It is
#: substituted inside a token as ``str(level)`` and recorded as is.
FactorValue = str | int | float | bool

#: The command tokens one level of a table factor stands for, possibly none.
Tokens = list[str]


class Task(TypedDict):
    """One cell of the campaign: a program, one factor combination, one input."""

    id: str
    program: str
    factors: dict[str, FactorValue]
    command: list[str]
    parser: str | None
    kind: str
    file: str
    run_dir: str
    status: TaskStatus
    slurm_job_id: str | None
    # Older files predate these; readers default them (see `tasks.task_argv`).
    redirect: NotRequired[bool]
    output_envs: NotRequired[bool]
    # Only present when the program declares products.
    products: NotRequired[list[str]]
    produced: NotRequired[bool]
    # The history of a run, written by the runners.
    #: When the local runner started and reaped the task's last run (``clock.iso``).
    started_at: NotRequired[str | None]
    finished_at: NotRequired[str | None]
    #: The exit code of the run that settled the task as ``done`` or ``failed``:
    #: the wrapper's under the local runner, ``outcome.json``'s under Slurm
    #: (None there for a run that never exited by itself).
    exit_code: NotRequired[int | None]
    #: The wrapper's exit code of the last local run that did *not* settle the
    #: task: one cut off by a stop (``interrupted``) or halted (`scut.halt`),
    #: whose task went back to ``pending``.  A field apart from `exit_code`, so
    #: that only a settled task has an `exit_code`.
    last_exit_code: NotRequired[int]
    #: The last local run was cut off by ``--until`` or a signal; cleared once it settles.
    interrupted: NotRequired[bool]
    #: The signal ``outcome.json`` says a Slurm run was killed by, if any.
    killed_by: NotRequired[int]
    #: A run of this task saw a dependency change while it ran, and was put
    #: back to ``pending``; kept through the rerun, as evidence (see `scut.halt`).
    dependency_changed: NotRequired[bool]


class TaskRef(TypedDict):
    """What `submit.slurm.run_one` is told about its task, to report its end
    and to name it if it halts the campaign (`scut.halt`).

    A plain dict, so that it unpickles on the node whatever scut is there.
    """

    #: The campaign's ``tasks.json``, absolute.
    tasks_path: str
    #: The task's id, for the halt record.
    task_id: str
    #: The task's 1-based position in ``tasks.json``.
    position: int
    #: How many tasks the campaign had when this one was submitted.
    total: int


class WrapperInvocation(TypedDict):
    """How the array starts the wrapper; resolved once, at build time."""

    wrapper_python: str
    wrapper_path: str
    #: ``major.minor.micro`` of `wrapper_python`, probed at build time.
    wrapper_python_version: NotRequired[str]


class SlurmTable(TypedDict, total=False):
    """``[slurm]`` as written, kept verbatim in ``tasks.json``.

    Nothing is required at build time: a campaign that only ever runs locally
    needs none of it.  ``scut submit`` turns it into a `SlurmSpec`, and that is
    where a missing key is refused.
    """

    experiment_name: str
    partition: str
    account: str
    #: ``sbatch --constraint``: node features, e.g. a CPU type on a mixed partition.
    constraint: str
    #: ``sbatch --qos``, for a site where the default QOS is not the one to use.
    qos: str
    #: Tasks per array, instead of scut's default (``submit.slurm.CHUNK``).
    array_size: int
    #: Tasks of the campaign running at once, at most.
    max_running: int


class ResourceLimitsTable(TypedDict, total=False):
    """``[resource_limits]`` as written; like `SlurmTable`, checked at submission."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int
    #: GPUs per task (``sbatch --gpus-per-task``); absent for none.
    gpus: NotRequired[int]


class PostprocessTable(TypedDict):
    """``[postprocess]``, checked at build and kept in ``tasks.json``: what runs
    once the campaign has finished (see `scut.postprocess`).  Recorded for
    every campaign built since the summary, unless it has neither; a file
    without it was built before, or wants nothing run at the end.
    """

    #: Write ``summary.json``, every started task's outcome in one file.
    summary: bool
    #: Argv tokens; ``${tasks_json}``, ``${campaign_dir}``, ``${postprocess_dir}``
    #: and ``${summary_json}`` are filled in when the hook is started, the rest
    #: at build.  Absent: the summary is all that runs.
    command: NotRequired[list[str]]
    #: What the command may take, as for ``[resource_limits]``; with a command only.
    time_limit_minutes: NotRequired[int]
    #: The job's CPUs, and so how many outcomes the summary reads at once.  Defaults to 1.
    cpus: NotRequired[int]
    #: Defaults to the campaign's ``[resource_limits]``; with a command only.
    mem_per_cpu: NotRequired[int]
    #: The job's partition, if not the campaign's.  A GPU campaign must say,
    #: so that its job does not sit on a GPU node by default.
    partition: NotRequired[str]
    #: GPUs for a command that computes on one; with a command only.
    gpus: NotRequired[int]


class PostprocessRun(TypedDict):
    """One generation of the hook, appended to ``TasksFile.postprocess_runs``
    by whichever runner started it."""

    #: 1, 2, ...: also the name of its directory under ``postprocess/``.
    generation: int
    #: The Slurm job; None for a local run.
    job_id: str | None
    #: When it was started (``clock.iso``).
    at: str
    #: The Slurm arrays it waits for; empty when nothing was left to wait for.
    after: list[str]
    #: A later ``scut submit`` cancelled it, since the campaign had work again.
    cancelled: NotRequired[bool]


class ExtensionRecord(TypedDict):
    """One ``scut build --extend``, appended to ``TasksFile.extensions``."""

    at: str
    config: str
    config_sha256: str
    variables: dict[str, str]
    variable_sources: dict[str, str]
    added: int
    new_arms: int
    allow_new_arms: bool


class GitFingerprint(TypedDict):
    """A ``git`` dependency: is the source the same?  See `scut.dependencies`."""

    path: str
    #: The full hash of the commit checked out at build.  The campaign is
    #: pinned to it: later checks compare the work tree with this commit,
    #: whatever ``HEAD`` is by then.
    commit: str
    #: ``git describe --tags --always`` of `commit`: a name for people, never compared.
    describe: str
    #: Whether the work tree differed from `commit` at build: tracked changes,
    #: or untracked files that are not ignored.  Only with ``--allow-dirty``.
    dirty: bool
    #: sha256 of that difference, only when dirty.  Checks compute the same
    #: difference from `commit` again, so an edit since build shows up even
    #: if the tree was already dirty.
    diff_sha256: NotRequired[str]
    #: The pin as written in the config (a tag, or a hash prefix), if any.
    expect: NotRequired[str]


class FileFingerprint(TypedDict):
    """A ``file`` dependency: are these bytes the same?  Typically a compiled
    binary, which a commit does not prove was rebuilt from that commit."""

    path: str
    sha256: str


class CommandFingerprint(TypedDict):
    """A ``command`` dependency: does this probe still print the same?

    It identifies what its output identifies and no more: for something chosen
    at run time (a solver registry, a ``PATH`` lookup), not for file contents.
    """

    argv: list[str]
    sha256: str


class DependencyRecord(TypedDict, total=False):
    """One ``[dependency.<name>]``, fingerprinted; it has at least one of the three."""

    git: GitFingerprint
    file: FileFingerprint
    command: CommandFingerprint


class TasksFile(TypedDict):
    """``tasks.json``: one campaign, and the record of how it was built."""

    wrapper_python: str
    wrapper_path: str
    tasks: list[Task]
    slurm: SlurmTable
    resource_limits: ResourceLimitsTable
    source_config: NotRequired[str]
    scut_version: NotRequired[str]
    # `git describe` of an editable checkout; None for an installed scut.
    scut_source: NotRequired[str | None]
    wrapper_python_version: NotRequired[str]
    variables: NotRequired[dict[str, str]]
    variable_sources: NotRequired[dict[str, str]]
    # Factor -> its levels; a table factor's are its level names (`Config.levels`).
    factors: NotRequired[dict[str, list[FactorValue]]]
    # Table factor -> level name -> its tokens (`Config.level_tokens`).  Only
    # present when the config has a table factor.
    level_tokens: NotRequired[dict[str, dict[str, Tokens]]]
    variants_per_instance: NotRequired[int]
    extensions: NotRequired[list[ExtensionRecord]]
    # Only present when the config declares dependencies; a file without it is
    # not checked at submit (see `scut.dependencies`).
    dependencies: NotRequired[dict[str, DependencyRecord]]
    # The numbered dir this was built in, as written into every run_dir.  A
    # reader of a campaign copied elsewhere (`products.read_campaign`) puts
    # run dirs back under wherever tasks.json now is.  Older files lack it.
    campaign_dir: NotRequired[str]
    # What runs once the campaign has finished (`scut.postprocess`); absent in
    # files built before the summary, or with nothing to run.
    postprocess: NotRequired[PostprocessTable]
    postprocess_runs: NotRequired[list[PostprocessRun]]
    #: Work has been submitted since the hook was last started, so the next
    #: one is due once nothing is pending.  Readers default it to True.
    postprocess_due: NotRequired[bool]


class HaltPoint(StrEnum):
    """When in its run a run found a dependency changed."""

    #: Before the program started: nothing ran.
    START = "start"
    #: After the program exited: the change happened while it ran.
    END = "end"


@dataclass(frozen=True, slots=True)
class HaltChange:
    """One file a run found changed; written by ``wrap.py`` (or ``run_one``)."""

    #: The ``[dependency.<name>]``, or ``scut-wrapper`` / ``scut`` for scut itself.
    dependency: str
    path: Path
    #: The sha256 recorded at build (at submit, for the wrapper and scut).
    expected: str
    #: The sha256 found; None when the file was missing or unreadable.
    found: str | None
    #: Fields this scut does not know; see `HaltRecord.unknown`.
    unknown: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "dependency": self.dependency,
            "path": str(self.path),
            "expected": self.expected,
            "found": self.found,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> HaltChange:
        known = {"dependency", "path", "expected", "found"}
        return cls(
            dependency=record["dependency"],
            path=Path(record["path"]),
            expected=record["expected"],
            found=record["found"],
            unknown={k: v for k, v in record.items() if k not in known},
        )


@dataclass(frozen=True, slots=True)
class HaltRecord:
    """``<campaign>/HALTED.json``: why the campaign stopped.  Written by the
    first run to notice, never rewritten; ``scut submit`` archives it under
    ``halts/`` once the change is undone (see `scut.halt`).

    A dataclass, not a ``TypedDict``: scut only reads it (``wrap.py``, which
    cannot import scut, writes it), so it is converted once, in `from_json`,
    and `to_json` gives back the same document for an alert's detail.
    """

    #: When the change was noticed, as the node's clock had it.
    at: datetime
    #: The host of the run that noticed.
    node: str
    #: That run's task id; None for a wrapper started by hand.
    task: str | None
    run_dir: Path
    when: HaltPoint
    changed: list[HaltChange]
    #: Fields this scut does not know, kept so that an alert made from a record
    #: a newer wrapper wrote does not drop them.
    unknown: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        """What the halt recorded, for a refusal and ``scut status``: one line per change."""
        task = f"task {self.task}" if self.task else str(self.run_dir)
        when = "before its run" if self.when is HaltPoint.START else "after its run"
        at = self.at.isoformat(timespec="seconds")
        lines = [f"halted at {at}: {task}, on {self.node}, found {when}:"]
        for c in self.changed:
            found = c.found[:12] if c.found else "nothing there"
            lines.append(
                f"  {c.dependency}: {c.path} should have sha256 {c.expected[:12]}, had {found}"
            )
        return "\n".join(lines)

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            # As ``wrap.py`` writes it, so that every reader of one record
            # renders it alike (an alert's key is made from it).
            "at": self.at.isoformat(timespec="seconds"),
            "node": self.node,
            "task": self.task,
            "run_dir": str(self.run_dir),
            "when": str(self.when),
            "changed": [c.to_json() for c in self.changed],
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> HaltRecord:
        known = {"at", "node", "task", "run_dir", "when", "changed"}
        return cls(
            at=datetime.fromisoformat(record["at"]),
            node=record["node"],
            task=record["task"],
            run_dir=Path(record["run_dir"]),
            when=HaltPoint(record["when"]),
            changed=[HaltChange.from_json(c) for c in record["changed"]],
            unknown={k: v for k, v in record.items() if k not in known},
        )


@dataclass(frozen=True, slots=True)
class ExpectedFile:
    """A file every run checks before and after it runs; see `scut.halt`."""

    #: The ``[dependency.<name>]`` it was declared as, or ``scut-wrapper``.
    name: str
    path: Path
    sha256: str


@dataclass(frozen=True, slots=True)
class NodeChecks:
    """What the wrapper is told to check, and note, in each run; see `tasks.task_argv`."""

    #: The campaign's ``HALTED.json``, absolute: a node starts the wrapper elsewhere.
    halt_file: Path
    expected: list[ExpectedFile]
    #: The tasks ask for a GPU, so each run notes which it got.
    record_gpus: bool = False


@dataclass(frozen=True, slots=True)
class ProgramSpec:
    """One ``[program.<name>]``, with its defaults filled in (see `config.program_spec`)."""

    command: list[str]
    parser: str | None
    redirect: bool
    output_envs: bool
    #: Files the run must leave in its run dir to count as ``produced``.
    products: list[str]


@dataclass(frozen=True, slots=True)
class DependencySpec:
    """One ``[dependency.<name>]`` as written; at least one of `git`, `file`, `command`."""

    #: A work tree, pinned to the commit checked out at build.
    git: str | None
    #: A file whose sha256 is recorded.
    file: str | None
    #: An argv whose stdout's sha256 is recorded.
    command: list[str] | None
    #: A revision (a tag, or a hash prefix) that `git` must be checked out at; only with `git`.
    expect: str | None


@dataclass(frozen=True, slots=True)
class ListFactor:
    """``name = [a, b, ...]`` under ``[factors]``: each level is a value,
    substituted inside a command token (``"--seed=${seed}"``)."""

    levels: list[FactorValue]


@dataclass(frozen=True, slots=True)
class TableFactor:
    """``[factors.<name>]``: each level has a name, and stands for a list of
    tokens that replaces a command token that is exactly ``${name}``.

    The name, not the tokens, is the level's identity: it is what goes into
    the variant slug, the run dir and ``task["factors"]``.
    """

    #: Level name -> its tokens, in file order.
    tokens: dict[str, Tokens]

    @property
    def levels(self) -> list[str]:
        """The level names, in file order."""
        return list(self.tokens)


#: One entry of ``[factors]``; see `config.factor_spec` for which TOML is which.
Factor = ListFactor | TableFactor


@dataclass(frozen=True, slots=True)
class Config:
    """A validated experiment config."""

    experiment_root: str
    #: ``[input.<name>].arguments``: a kind, then ``path|<glob>``.
    inputs: dict[str, list[str]]
    #: In file order, which is the order of a block's arms.
    programs: dict[str, ProgramSpec]
    slurm: SlurmTable
    resource_limits: ResourceLimitsTable
    #: ``[factors]``, in file order, which is the order they combine in.
    factors: dict[str, Factor]
    #: ``[dependency.<name>]``, in file order; empty when none are declared.
    dependencies: dict[str, DependencySpec]
    #: ``[postprocess]``, the summary on unless it says otherwise; None when it
    #: turns the summary off and has no command.
    postprocess: PostprocessTable | None = None

    def levels(self) -> dict[str, list[FactorValue]]:
        """Factor -> its levels, a table factor's being its level names: what
        arms are combined, named and counted by, whichever form a factor has."""
        # A new list each: a table factor's names are `list[str]`, which a
        # `list[FactorValue]` cannot be without a copy.
        return {name: list[FactorValue](f.levels) for name, f in self.factors.items()}

    def level_tokens(self) -> dict[str, dict[str, Tokens]]:
        """Table factor -> level name -> its tokens; empty without table factors."""
        return {name: f.tokens for name, f in self.factors.items() if isinstance(f, TableFactor)}


@dataclass(frozen=True, slots=True)
class SlurmSpec:
    """What a Slurm submission needs from ``[slurm]``; see `submit.slurm.slurm_spec`."""

    experiment_name: str
    partition: str
    #: Optional: without it Slurm charges the user's default account, which
    #: on some clusters is a restrictive one (DelftBlue's innovation).
    account: str | None = None
    #: Passed to sbatch only when set: campaigns without them submit as before.
    constraint: str | None = None
    qos: str | None = None
    #: Tasks per array; None for scut's default.  The cluster's limits and the
    #: quota can only lower it (`limits.array_size`).
    array_size: int | None = None
    #: The most tasks running at once; None for no cap of scut's (submitit
    #: still throttles each array to 256).
    max_running: int | None = None


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """What a Slurm submission needs from ``[resource_limits]``, per array task."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int
    #: 0 asks for none, and nothing about GPUs reaches sbatch.
    gpus: int = 0
