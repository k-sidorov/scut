"""Reading an experiment config: ``${}`` substitution, then validation.

Two program schemas are accepted, and the split is deliberate rather than
transitional:

**Current** -- the config describes the *experiment's own command*, and the
wrapper is the tool's business::

    [program.solve]
    command     = ["uv", "run", "python", "main.py", "--solver", "${solver}"]
    parser      = "parsers/mine.py"  # optional
    redirect    = true               # optional, default true
    output_envs = false              # optional, default false

**Legacy** -- ``binary`` + ``arguments``, where the caller was expected to
spell ``runwrap.py run --parser ... --redir`` themselves and bury the real
command inside it.  Still read, so a config written against the old harness
keeps working (and so the golden test in ``tests/`` can prove the extraction
changed nothing), but it is not what the README documents.
"""

from __future__ import annotations

import string
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .model import Config, DependencySpec, ProgramSpec


class ScutError(Exception):
    """scut cannot carry on; the message says why, in a line.

    Raised by library code and reported by ``cli.main``, which logs it and
    exits 1 -- so ``config``, ``tasks`` and the runners can be called (and
    tested) without anything calling ``sys.exit`` underneath them.  A request
    scut *declines*, with a remedy, is a `Refusal` instead.
    """


def parse_defines(raw_defines: list[str]) -> dict[str, str]:
    variables = {}
    for item in raw_defines:
        if "=" not in item:
            raise ScutError(f"-D{item!r} is not in KEY=VALUE form")
        key, _, value = item.partition("=")
        if not value:
            raise ScutError(
                f"-D{key} was given an empty value — "
                f"if this came from an unset shell variable, that's the bug to fix"
            )
        variables[key] = value
        logger.debug(f"-D{key}={value}")
    return variables


def substitute(raw_toml: str, variables: dict[str, str], config_path: Path) -> str:
    """Resolve ``${name}`` against `variables`.

    ``${name}`` rather than ``{name}`` specifically to avoid colliding with
    TOML's own inline-table syntax.  Factor placeholders are *not* resolved
    here -- they are resolved per task, after the product is expanded, so they
    are left alone by pre-seeding them as literals.
    """
    template = string.Template(raw_toml)
    passthrough = {f: f"${{{f}}}" for f in deferred_names(raw_toml)}

    try:
        return template.substitute(**{**passthrough, **variables})
    except KeyError as e:
        missing = e.args[0]
        raise ScutError(
            f"{config_path} references ${{{missing}}}, but no -D{missing}=... was "
            f"supplied, no [factors] entry declares it, and it is not one of "
            f"the per-task placeholders {TASK_PLACEHOLDERS}"
        ) from None


#: Resolved per task in `tasks.py`, not per config: the input file, its kind
#: (the first token of the [input] arguments) and its glob-relative run name.
TASK_PLACEHOLDERS = ("input", "kind", "name")


def referenced_names(raw_toml: str) -> dict[str, int]:
    """Every ``${name}``/``$name`` in the document -> the 1-based line it first
    appears on, in order of first appearance."""
    pattern = string.Template.pattern
    first: dict[str, int] = {}
    for m in pattern.finditer(raw_toml):
        name = m.group("named") or m.group("braced")
        if name and name not in first:
            first[name] = raw_toml.count("\n", 0, m.start()) + 1
    return first


def deferred_names(raw_toml: str) -> list[str]:
    """Per-task placeholders are legitimate ${...} that must survive the config
    pass intact: they are resolved once per task, after the product is
    expanded.  Factor names, plus the built-ins every task carries."""
    return _declared_factor_names(raw_toml) + list(TASK_PLACEHOLDERS)


def missing_names(raw_toml: str, variables: dict[str, str]) -> list[str]:
    """Referenced, not deferred, not supplied -- in order of first appearance."""
    deferred = set(deferred_names(raw_toml))
    return [n for n in referenced_names(raw_toml) if n not in deferred and n not in variables]


def _declared_factor_names(raw_toml: str) -> list[str]:
    """The keys of ``[factors]``, read before substitution.

    Chicken-and-egg: substitution must leave factor placeholders alone, but the
    factor names live in the document being substituted.  A line-level scan of
    the ``[factors]`` table is enough -- the keys are plain identifiers, and
    getting this wrong fails loudly at substitution rather than silently.
    """
    names: list[str] = []
    in_factors = False
    for line in raw_toml.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_factors = s in ("[factors]", "[ factors ]")
            continue
        if in_factors and "=" in s and not s.startswith("#"):
            names.append(s.split("=", 1)[0].strip())
    return names


class CannotAsk(Exception):  # noqa: N818 -- names the outcome, read as `except CannotAsk`
    """Raised by an `ask` callback that cannot reach anyone; says why."""


#: `ask(names, context, defaults)` in `load`: context maps a name to
#: (``file:line``, line); defaults maps a name to the value to offer, if any.
AskFn = Callable[[list[str], dict[str, tuple[str, str]], dict[str, str]], dict[str, str]]


@dataclass(frozen=True, slots=True)
class Variable:
    """One ``${name}`` a config needs, and what is known about its value so far."""

    name: str
    #: None when nothing supplies it (or ``--reprompt`` asks again).
    value: str | None
    #: ``define`` (``-D``), ``stored`` (typed at an earlier build), or ``missing``.
    source: str
    #: Every 1-based line that uses it, in order; the first is where to point.
    lines: tuple[int, ...]
    #: The stored value, offered rather than used (``--reprompt``), if any.
    default: str | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    """What a build of `config_path` would use, before anything is asked.

    `resolve` makes one without prompting, logging or failing on a missing
    value, so a form can show every variable at once; `apply` turns it, with
    the values that were missing, into a `Config`.
    """

    config_path: Path
    raw: str
    variables: tuple[Variable, ...]
    #: Every ``-D``, in command-line order, used or not: all of them are recorded.
    defines: dict[str, str]
    #: ``-D`` names the config never mentions: a typo'd placeholder, probably.
    unused_defines: tuple[str, ...]
    #: Stored names the config no longer mentions; left in place.
    unreferenced_stored: tuple[str, ...]
    store_file: Path

    def line(self, n: int) -> str:
        return self.raw.splitlines()[n - 1].strip()

    def missing(self) -> list[str]:
        return [v.name for v in self.variables if v.value is None]


def _uses(raw: str, names: set[str]) -> dict[str, tuple[int, ...]]:
    found: dict[str, list[int]] = {}
    for m in string.Template.pattern.finditer(raw):
        name = m.group("named") or m.group("braced")
        if name in names:
            line = raw.count("\n", 0, m.start()) + 1
            if line not in found.setdefault(name, []):
                found[name].append(line)
    return {n: tuple(v) for n, v in found.items()}


def resolve(
    config_path: Path,
    defines: list[str],
    *,
    forget: tuple[str, ...] = (),
    reprompt: bool = False,
) -> Plan:
    """-D -> stored, for every variable the config needs; nothing is asked or logged."""
    from . import variables as vars_mod

    defined = parse_defines(defines)
    raw = config_path.read_text()
    referenced = referenced_names(raw)
    stored = {k: v for k, v in vars_mod.load_stored(config_path).items() if k not in forget}
    deferred = set(deferred_names(raw))
    names = [n for n in referenced if n not in deferred]
    uses = _uses(raw, set(names))
    out = []
    for n in names:
        if n in defined:
            out.append(Variable(n, defined[n], "define", uses[n]))
        elif n in stored and not reprompt:
            out.append(Variable(n, stored[n], "stored", uses[n]))
        else:
            out.append(Variable(n, None, "missing", uses[n], default=stored.get(n)))
    return Plan(
        config_path=config_path,
        raw=raw,
        variables=tuple(out),
        defines=defined,
        unused_defines=tuple(sorted(set(defined) - set(referenced))),
        unreferenced_stored=tuple(sorted(set(stored) - set(referenced))),
        store_file=vars_mod.store_path(config_path),
    )


def apply(plan: Plan, values: dict[str, str]) -> tuple[Config, dict[str, str], dict[str, str]]:
    """`plan` with `values` for its missing variables -> (config, variables, sources).

    A value in `values` for a variable that already has one overrides it, with
    source ``prompt``: that is a form's edit of a stored value.  Raises
    `ScutError` for anything still missing, or a variable shadowing a factor.
    """
    # In the order `tasks.json` has always recorded them: every -D, then stored
    # values in file order, then what was typed.
    variables = dict(plan.defines)
    sources = dict.fromkeys(plan.defines, "define")
    for v in plan.variables:
        if v.source == "stored" and v.name not in values:
            assert v.value is not None  # noqa: S101 -- narrowing
            variables[v.name], sources[v.name] = v.value, "stored"
    for name, value in values.items():
        if name not in plan.defines:
            variables[name], sources[name] = value, "prompt"
    missing = [v for v in plan.variables if v.name not in variables]
    if missing:
        raise ScutError(
            f"{plan.config_path} references variable(s) with no value: "
            + ", ".join(f"${{{v.name}}} (line {v.lines[0]})" for v in missing)
            + "\nsupply "
            + " ".join(f"-D{v.name}=..." for v in missing)
        )
    raw_cfg = tomllib.loads(substitute(plan.raw, variables, plan.config_path))
    cfg = validate(raw_cfg, plan.config_path)

    # The factor scan in `_declared_factor_names` is line-based; a factor it
    # misses (dotted key, inline table) would be treated as a config variable,
    # and its value would replace every level.  Refuse rather than run that.
    shadowed = sorted(set(variables) & set(cfg.factors))
    if shadowed:
        raise ScutError(
            f"{shadowed} are [factors] in {plan.config_path} but were also given a value "
            f"({', '.join(sources[n] for n in shadowed)}) — that would replace every "
            f"level; declare factors as plain `name = [...]` lines under [factors]"
        )
    return cfg, variables, sources


def announce(plan: Plan) -> None:
    """Log what the build is about to rely on: unused ``-D``s, and every stored value
    (an absolute path that is gone is a warning).  Before any prompt or form."""
    from . import variables as vars_mod

    if plan.unused_defines:
        logger.warning(
            f"-D value(s) {sorted(plan.unused_defines)} were supplied but never "
            f"referenced in {plan.config_path} — check for a typo'd placeholder name"
        )
    for v in plan.variables:
        if v.source == "stored":
            assert v.value is not None  # noqa: S101 -- narrowing
            vars_mod.check_recollected(v.name, v.value, plan.store_file)
    if plan.unreferenced_stored:
        logger.debug(
            f"stored value(s) {list(plan.unreferenced_stored)} in {plan.store_file} are not "
            f"referenced by {plan.config_path}; left in place"
        )


def load(
    config_path: Path,
    defines: list[str],
    *,
    ask: AskFn | None = None,
    forget: tuple[str, ...] = (),
    reprompt: bool = False,
) -> tuple[Config, dict[str, str], dict[str, str], dict[str, str]]:
    """-> (the validated config, the variables that produced it, where each came from,
    the values `ask` supplied this time -- for the caller to store unless the
    build fails with an error; see `scut.variables`).

    Each variable is resolved ``-D`` -> stored -> `ask` -> error; see
    `scut.variables`.  `ask(names, context, defaults)` gets the missing names in
    file order and, per name, (``file:line``, that line) where it is first used;
    it returns a value for every name, or raises `CannotAsk`.  `forget` names
    stored values to ignore.  With `reprompt`, every stored value is asked again,
    offered as the default.  This is `resolve`, the line prompts, then `apply`.
    """
    plan = resolve(config_path, defines, forget=forget, reprompt=reprompt)
    announce(plan)

    prompted: dict[str, str] = {}
    missing = plan.missing()
    why_not = None
    if missing and ask is not None:
        context = {
            n: (f"{config_path.name}:{v.lines[0]}", plan.line(v.lines[0]))
            for v in plan.variables
            if (n := v.name) in missing
        }
        defaults = {v.name: v.default for v in plan.variables if v.default is not None}
        try:
            prompted = ask(missing, context, {n: defaults[n] for n in missing if n in defaults})
        except CannotAsk as e:
            why_not = str(e)
        else:
            missing = []
    if missing:
        by_name = {v.name: v for v in plan.variables}
        raise ScutError(
            f"{config_path} references variable(s) with no value: "
            + ", ".join(f"${{{n}}} (line {by_name[n].lines[0]})" for n in missing)
            + "\nsupply "
            + " ".join(f"-D{n}=..." for n in missing)
            + (f" ({why_not})" if why_not else "")
        )
    cfg, variables, sources = apply(plan, prompted)
    return cfg, variables, sources, prompted


REQUIRED_SECTIONS = ("experiment_root", "input", "program", "slurm", "resource_limits")


def validate(cfg: dict[str, Any], config_path: Path | str) -> Config:
    """The one place a ``tomllib`` dict becomes a `Config`; dies if it can't."""
    for key in REQUIRED_SECTIONS:
        if key not in cfg:
            raise ScutError(f"{config_path} has no {key!r} — required")

    for pname, pcfg in cfg["program"].items():
        legacy = "binary" in pcfg or "arguments" in pcfg
        current = "command" in pcfg
        if legacy and current:
            raise ScutError(
                f"[program.{pname}] mixes the current schema (`command`) with the "
                f"legacy one (`binary`/`arguments`) — pick one"
            )
        if not legacy and not current:
            raise ScutError(f"[program.{pname}] has neither `command` nor `binary`/`arguments`")
        if current and not isinstance(pcfg["command"], list):
            raise ScutError(
                f"[program.{pname}].command must be a list of tokens, not a string — "
                f"scut never runs anything through a shell"
            )
        products = pcfg.get("products", [])
        if not isinstance(products, list) or not all(
            isinstance(p, str) and p and not Path(p).is_absolute() and ".." not in Path(p).parts
            for p in products
        ):
            raise ScutError(
                f"[program.{pname}].products must be a list of file names relative "
                f"to the run dir (no absolute paths, no `..`)"
            )
        if legacy and products:
            raise ScutError(
                f"[program.{pname}] declares `products` with the legacy schema; scut "
                f"does not run that wrapper, so it cannot check them — use `command`"
            )
        if legacy:
            logger.warning(
                f"[program.{pname}] uses the legacy `binary`/`arguments` schema. "
                f"The current form is `command = [...]` plus an optional "
                f'`parser = "..."`; scut runs the wrapper itself.'
            )

    for fname, levels in cfg.get("factors", {}).items():
        if not isinstance(levels, list) or not levels:
            raise ScutError(f"[factors].{fname} must be a non-empty list of levels")

    return Config(
        experiment_root=cfg["experiment_root"],
        inputs={name: list(icfg["arguments"]) for name, icfg in cfg["input"].items()},
        programs={name: program_spec(pcfg) for name, pcfg in cfg["program"].items()},
        slurm=cfg["slurm"],
        resource_limits=cfg["resource_limits"],
        factors=cfg.get("factors", {}),
        dependencies={
            name: dependency_spec(name, dcfg) for name, dcfg in cfg.get("dependency", {}).items()
        },
    )


DEPENDENCY_KEYS = ("git", "file", "command", "expect")


def dependency_spec(name: str, dcfg: Any) -> DependencySpec:
    """One ``[dependency.<name>]``, checked; see `scut.dependencies` for what each key records."""
    where = f"[dependency.{name}]"
    if not isinstance(dcfg, dict):
        raise ScutError(f"{where} must be a table with `git`, `file` and/or `command`")
    unknown = sorted(set(dcfg) - set(DEPENDENCY_KEYS))
    if unknown:
        raise ScutError(f"{where} has unknown key(s) {unknown}; known: {list(DEPENDENCY_KEYS)}")
    if not any(k in dcfg for k in ("git", "file", "command")):
        raise ScutError(f"{where} needs at least one of `git`, `file` or `command`")
    if "expect" in dcfg and "git" not in dcfg:
        raise ScutError(f"{where}.expect pins a commit, so it needs `git` (the work tree)")
    for key in ("git", "file", "expect"):
        if key in dcfg and not (isinstance(dcfg[key], str) and dcfg[key]):
            raise ScutError(f"{where}.{key} must be a non-empty string")
    command = dcfg.get("command")
    if command is not None and not (
        isinstance(command, list) and command and all(isinstance(t, str) for t in command)
    ):
        raise ScutError(
            f"{where}.command must be a non-empty list of tokens, not a string — "
            f"scut never runs anything through a shell"
        )
    return DependencySpec(
        git=dcfg.get("git"),
        file=dcfg.get("file"),
        command=list(command) if command is not None else None,
        expect=dcfg.get("expect"),
    )


def program_spec(pcfg: dict[str, Any]) -> ProgramSpec:
    """Normalise either schema into ``{command, parser, redirect, output_envs}``.

    The legacy form's command *is* a wrapper invocation, so it is passed
    through untouched and marked ``wrapped: False`` -- scut must not wrap an
    invocation that already wraps itself, or the events file gets written
    twice by two different wrappers.
    """
    if "command" in pcfg:
        return ProgramSpec(
            command=list(pcfg["command"]),
            parser=pcfg.get("parser"),
            redirect=bool(pcfg.get("redirect", True)),
            # Off by default: env.txt is a few KB per run, which is real
            # money across a six-thousand-task campaign, and most runs
            # never need it.  Turn it on for the campaign where "it worked
            # on my node and not on that one" is the question.
            output_envs=bool(pcfg.get("output_envs", False)),
            # Files the run must leave in its run dir to count as
            # `produced`; checked by the wrapper after exit.
            products=list(pcfg.get("products", [])),
            wrapped=True,
        )
    return ProgramSpec(
        command=[pcfg["binary"], *list(pcfg.get("arguments", []))],
        parser=None,
        redirect=False,
        output_envs=False,
        products=[],
        wrapped=False,
    )


class Refusal(Exception):  # noqa: N818 -- a refusal is not an error; see docstring
    """A request scut will not carry out, with what to do instead.

    Separate from `ScutError` so that ``--json`` callers get the remedy as a
    field instead of having to scrape it from a log line.
    """

    def __init__(self, message: str, remedy: str | None = None):
        super().__init__(message)
        self.message, self.remedy = message, remedy
