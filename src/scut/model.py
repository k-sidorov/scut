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

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

TaskStatus = Literal["pending", "submitted", "done", "failed"]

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
    wrapped: NotRequired[bool]
    # Only present when the program declares products.
    products: NotRequired[list[str]]
    produced: NotRequired[bool]
    # The history of a run, written by the runners.
    started_at: NotRequired[str | None]
    finished_at: NotRequired[str | None]
    exit_code: NotRequired[int | None]
    last_exit_code: NotRequired[int]
    interrupted: NotRequired[bool]
    killed_by: NotRequired[int]


class TaskRef(TypedDict):
    """What `submit.slurm.run_one` is told about its task, to report its end.

    A plain dict, so that it unpickles on the node whatever scut is there.
    """

    tasks_path: str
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


class ResourceLimitsTable(TypedDict, total=False):
    """``[resource_limits]`` as written; like `SlurmTable`, checked at submission."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int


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


@dataclass(frozen=True, slots=True)
class ProgramSpec:
    """One ``[program.<name>]``, either schema, normalised (see `config.program_spec`)."""

    command: list[str]
    parser: str | None
    redirect: bool
    output_envs: bool
    #: Files the run must leave in its run dir to count as ``produced``.
    products: list[str]
    #: False for the legacy schema, whose command already invokes a wrapper.
    wrapped: bool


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
    account: str


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """What a Slurm submission needs from ``[resource_limits]``, per array task."""

    time_limit_minutes: int
    cpus: int
    mem_per_cpu: int
