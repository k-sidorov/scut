"""Reading an experiment config: ``${}`` substitution, then validation.

A program is the *experiment's own command*; the wrapper is the tool's
business::

    [program.solve]
    command     = ["uv", "run", "python", "main.py", "--solver", "${solver}"]
    parser      = "parsers/mine.py"  # optional
    redirect    = true               # optional, default true
    output_envs = false              # optional, default false

**From a config to TOML.** A config is TOML with ``${name}`` placeholders,
and it need not be TOML until they are filled: a ``-D`` value can supply TOML
syntax as well as a string (``arm = [${arms}]`` with ``-Darms='"a", "b"'``).
So substitution is textual, and there is deliberately no grammar for
"TOML plus placeholders": a placeholder may stand anywhere, and TOML itself is
left to `tomllib`. What scut reads of the text is lexical, and each kind of
thing it reads is one named group of a regex. `TOML_LEXEME` holds TOML's
strings and comments, and `PLACEHOLDER` holds ``${name}``, the ``$$`` escape
and an invalid ``${``. `Plan.resolve` and `Plan.apply` (which `load` calls in
turn, and the build form separately) run these stages:

1. `uncommented` drops every comment, keeping every line, so a header that
   mentions ``$EXPERIMENT_RUN_DIR`` or a ``${name}`` asks for nothing. The
   remaining stages read only this text, so detection and substitution agree.
2. `referenced_names` finds each ``${name}`` and the line it is first on,
   refusing an invalid ``${``. Each name not deferred (stage 3) is resolved
   ``-D`` -> stored -> prompt -> error (`scut.variables`).
3. `declared_factor_names` parses the text with every placeholder read as
   ``0``, to learn the factors. Their ``${name}``, and the per-task
   `TASK_PLACEHOLDERS`, are *deferred*: kept as written for stage 5.
4. `substitute` fills every other ``${name}`` and turns ``$$`` into ``$``. The
   result is TOML, which `tomllib` parses and `validate` checks.
5. Per task, `tasks._resolve` fills the deferred names in each command token,
   and only those, so that an escape undone in stage 4 stays undone.

Only the braced ``${name}`` is a placeholder. Commands never go through a
shell, so a bare ``$`` in a token (awk's ``$1``, a regex, a ``$HOME`` meant for
``sh -c``) is literal far more often than it is a scut variable. Placeholders
in comments, and bare ``$name``, both used to cause refusals (issue #35), and
the fix those refusals suggested, a dummy ``-D`` value, was then remembered and
reused without a word.

``[factors]`` come in two forms (`model.ListFactor`, `model.TableFactor`).  A
**list** factor's level is a value substituted inside a token
(``"--seed=${seed}"``).  A **table** factor (``[factors.<name>]``) names each
level and maps it to a list of tokens, which replace a token that is exactly
``${name}``: that is how an arm differing in more than one token, or in a flag
being absent, is written once rather than as one program per cell.
`Config.levels` gives level *names* for a table factor, so everything that
combines, names or counts arms reads one shape whatever the form.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from loguru import logger

from .model import (
    Config,
    DependencySpec,
    Factor,
    FactorValue,
    ListFactor,
    PostprocessTable,
    ProgramSpec,
    TableFactor,
    Tokens,
)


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


#: A placeholder ``${name}``, the ``$$`` escape, or an ``invalid`` ``${`` that
#: opens no valid ``${name}``. `string.Template` was used before this regex,
#: and its pattern also read a bare ``$name`` as a placeholder and raised on a
#: ``$`` followed by anything else (``$1``). Here a bare ``$`` is literal, and
#: the only error is a ``${`` that looks like a placeholder but cannot be one.
#: ``$$`` still gives ``$``, so configs that escaped a dollar keep working.
PLACEHOLDER = re.compile(
    r"""
    \$(?:
      (?P<escaped>\$)
    | \{(?P<braced>[_a-zA-Z][_a-zA-Z0-9]*)\}
    | (?P<invalid>\{)
    )
    """,
    re.VERBOSE | re.ASCII,
)


def fill(text: str, values: Mapping[str, object]) -> str:
    """`text` with each ``${name}`` replaced by ``str(values[name])`` and ``$$`` by ``$``.

    Raises `KeyError` naming a placeholder with no value, for `substitute` to
    explain, and `ValueError` for an invalid ``${``, which `referenced_names`
    has already refused with its line.
    """

    def one(m: re.Match[str]) -> str:
        if m.group("escaped") is not None:
            return "$"
        if m.group("invalid") is not None:
            raise ValueError(m.start())
        return str(values[m.group("braced")])

    return PLACEHOLDER.sub(one, text)


#: The TOML lexemes that decide whether a ``#`` starts a comment, one named
#: alternative each (TOML 1.0, "Comment" and "String"). Scanning left to right,
#: a string is consumed whole, so a ``#`` inside it is never seen as a comment.
#: The multi-line forms come first, or ``""`` would match as an empty basic
#: string. A multi-line string may end with up to two quotes of its own before
#: the closing three, hence ``{3,5}``. A comment stops before its newline, so
#: removing it keeps every line in place. Text matching none of these (keys,
#: numbers, brackets, placeholders outside strings) is passed through as is,
#: one character at a time.
TOML_LEXEME = re.compile(
    "|".join(
        [
            r'(?P<ml_basic>"""(?:[^"\\]|\\[\s\S]|"(?!""))*"{3,5})',
            r"(?P<ml_literal>'''[\s\S]*?'{3,5})",
            r'(?P<basic>"(?:[^"\\\n]|\\.)*")',
            r"(?P<literal>'[^'\n]*')",
            r"(?P<comment>#[^\n]*)",
        ]
    )
)


def uncommented(raw_toml: str) -> str:
    """`raw_toml` with every comment removed, and every line kept (stage 1).

    TOML parses the result exactly as it parses the file, and a line number in
    it is the same line in the file.
    """
    return TOML_LEXEME.sub(lambda m: "" if m.group("comment") is not None else m.group(), raw_toml)


def substitute(
    raw_toml: str, variables: dict[str, str], deferred: list[str], config_path: Path
) -> str:
    """Resolve ``${name}`` against `variables` (stage 4).

    ``${name}`` rather than ``{name}`` specifically to avoid colliding with
    TOML's own inline-table syntax.  The `deferred` names (see `deferred_names`)
    are *not* resolved here -- they are resolved per task, after the product is
    expanded, so they are left alone by pre-seeding them as literals.
    """
    passthrough = {f: f"${{{f}}}" for f in deferred}

    try:
        return fill(raw_toml, {**passthrough, **variables})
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
#: Resolved when the ``[postprocess]`` hook is started, which is after the
#: campaign exists: its ``tasks.json``, the directory of this generation of
#: the hook, and the summary in it.  Only ``[postprocess].command`` may use
#: them (`validate`).
POSTPROCESS_PLACEHOLDERS = ("tasks_json", "campaign_dir", "postprocess_dir", "summary_json")


def referenced_names(text: str, config_path: Path) -> dict[str, int]:
    """Every ``${name}`` in `text` (`uncommented`) -> the 1-based line it first
    appears on, in order of first appearance (stage 2).

    A ``${`` that opens no valid ``${name}`` is refused here, with its line,
    before anything is asked for, so nobody types values into a build that is
    then refused. (`string.Template` raised a bare ``ValueError`` instead.)
    """
    first: dict[str, int] = {}
    for m in PLACEHOLDER.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        if m.group("invalid") is not None:
            raise ScutError(
                f"{config_path}:{line}: `${{` does not start a ${{name}} placeholder "
                f"(a name is letters, digits and _); write `$${{` for a literal `${{`"
            )
        name = m.group("braced")
        if name and name not in first:
            first[name] = line
    return first


def deferred_names(factor_names: list[str]) -> list[str]:
    """Per-task placeholders are legitimate ${...} that must survive the config
    pass intact: they are resolved once per task, after the product is
    expanded.  Factor names, plus the built-ins every task carries and the
    ones the postprocess hook is given."""
    return factor_names + list(TASK_PLACEHOLDERS) + list(POSTPROCESS_PLACEHOLDERS)


def declared_factor_names(raw_toml: str, config_path: Path) -> list[str]:
    """The names of ``[factors]``, read before substitution (stage 3).

    Chicken-and-egg: substitution must leave factor placeholders alone, but the
    factor names live in the document being substituted, which need not be
    TOML until it is (``arm = [${arms}]``).  So it is parsed with every
    placeholder replaced by ``0``: a value wherever a value can go, and a valid
    bare key and string content elsewhere.  The factors are then whatever TOML
    says they are, however they were written (``[factors]``,
    ``[factors.<name>]``, ``factors.seed = [...]``).
    """

    def neutral(m: re.Match[str]) -> str:
        return "0" if m.group("braced") else m.group()

    try:
        doc = tomllib.loads(PLACEHOLDER.sub(neutral, raw_toml))
    except tomllib.TOMLDecodeError as e:
        raise ScutError(
            f"{config_path} is not valid TOML, even reading each ${{name}} as a value: {e}"
        ) from None
    factors = doc.get("factors", {})
    return list(factors) if isinstance(factors, dict) else []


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
class Loaded:
    """A config file read, with the variables substituted into it."""

    config: Config
    #: Each variable's value, as substituted.
    variables: dict[str, str]
    #: Where each value came from: ``define``, ``stored`` or ``prompt``.
    sources: dict[str, str]
    #: The values asked for this time (at the prompt or in the form), for the
    #: caller to store unless the build fails with an error; see `scut.variables`.
    prompted: dict[str, str]


@dataclass(frozen=True, slots=True)
class Plan:
    """What a build of `config_path` would use, before anything is asked.

    `resolve` makes one without prompting, logging or failing on a missing
    value, so a form can show every variable at once; `apply` turns it, with
    the values that were missing, into a `Config`.
    """

    config_path: Path
    #: The file as written: only to show the user their own line.
    raw: str
    #: `raw` without its comments (`uncommented`): what every stage reads.
    text: str
    variables: tuple[Variable, ...]
    #: Every ``-D``, in command-line order, used or not: all of them are recorded.
    defines: dict[str, str]
    #: Placeholders resolved per task, not here: factor names and the built-ins.
    deferred: tuple[str, ...]
    #: ``-D`` names the config never mentions: a typo'd placeholder, probably.
    unused_defines: tuple[str, ...]
    #: Stored names the config no longer mentions; left in place.
    unreferenced_stored: tuple[str, ...]
    store_file: Path

    @classmethod
    def resolve(
        cls,
        config_path: Path,
        defines: list[str],
        *,
        forget: tuple[str, ...] = (),
        reprompt: bool = False,
    ) -> Self:
        """-D -> stored, for every variable the config needs; nothing is asked or logged."""
        from . import variables as vars_mod

        defined = parse_defines(defines)
        raw = config_path.read_text()
        # The stages of the module docstring, in order.
        text = uncommented(raw)
        referenced = referenced_names(text, config_path)
        stored = {k: v for k, v in vars_mod.load_stored(config_path).items() if k not in forget}
        deferred = deferred_names(declared_factor_names(text, config_path))
        names = [n for n in referenced if n not in deferred]
        uses = _uses(text, set(names))
        out = []
        for n in names:
            if n in defined:
                out.append(Variable(n, defined[n], "define", uses[n]))
            elif n in stored and not reprompt:
                out.append(Variable(n, stored[n], "stored", uses[n]))
            else:
                out.append(Variable(n, None, "missing", uses[n], default=stored.get(n)))
        return cls(
            config_path=config_path,
            raw=raw,
            text=text,
            variables=tuple(out),
            defines=defined,
            deferred=tuple(deferred),
            unused_defines=tuple(sorted(set(defined) - set(referenced))),
            unreferenced_stored=tuple(sorted(set(stored) - set(referenced))),
            store_file=vars_mod.store_path(config_path),
        )

    def line(self, n: int) -> str:
        return self.raw.splitlines()[n - 1].strip()

    def code_line(self, n: int) -> str:
        """Line `n` without its comment."""
        return self.text.splitlines()[n - 1].strip()

    def missing(self) -> list[str]:
        return [v.name for v in self.variables if v.value is None]

    def apply(self, values: dict[str, str]) -> Loaded:
        """This plan with `values` for its missing variables -> the config, and its variables.

        A value in `values` for a variable that already has one overrides it, with
        source ``prompt``: that is a form's edit of a stored value.  Raises
        `ScutError` for anything still missing, or a variable shadowing a factor.
        """
        # In the order `tasks.json` has always recorded them: every -D, then stored
        # values in file order, then what was typed.
        variables = dict(self.defines)
        sources = dict.fromkeys(self.defines, "define")
        for v in self.variables:
            if v.source == "stored" and v.name not in values:
                assert v.value is not None  # noqa: S101 -- narrowing
                variables[v.name], sources[v.name] = v.value, "stored"
        for name, value in values.items():
            if name not in self.defines:
                variables[name], sources[name] = value, "prompt"
        missing = [v for v in self.variables if v.name not in variables]
        if missing:
            raise ScutError(
                f"{self.config_path} references variable(s) with no value: "
                + ", ".join(f"${{{v.name}}} (line {v.lines[0]})" for v in missing)
                + "\nsupply "
                + " ".join(f"-D{v.name}=..." for v in missing)
            )
        raw_cfg = tomllib.loads(
            substitute(self.text, variables, list(self.deferred), self.config_path)
        )
        cfg = validate(raw_cfg, self.config_path)

        # A -D value for a factor would replace every level: `substitute` lets
        # `variables` win over the deferred names.  Refuse rather than run that.
        shadowed = sorted(set(variables) & set(cfg.factors))
        if shadowed:
            raise ScutError(
                f"{shadowed} are [factors] in {self.config_path} but were also given a value "
                f"({', '.join(sources[n] for n in shadowed)}) — that would replace every "
                f"level; drop the -D, or rename the factor"
            )
        return Loaded(config=cfg, variables=variables, sources=sources, prompted=values)

    def log_caveats(self) -> None:
        """Log what may not be as the caller meant it: a ``-D`` nothing uses, each value
        reused from an earlier build (a warning if it is a path that is gone), and
        stored values no longer used.  Before anything is built."""
        from . import variables as vars_mod

        if self.unused_defines:
            logger.warning(
                f"-D value(s) {sorted(self.unused_defines)} were supplied but never "
                f"referenced in {self.config_path} — check for a typo'd placeholder name"
            )
        for v in self.variables:
            if v.source == "stored":
                assert v.value is not None  # noqa: S101 -- narrowing
                vars_mod.check_recollected(v.name, v.value, self.store_file)
        if self.unreferenced_stored:
            logger.debug(
                f"stored value(s) {list(self.unreferenced_stored)} in {self.store_file} are not "
                f"referenced by {self.config_path}; left in place"
            )


def _uses(text: str, names: set[str]) -> dict[str, tuple[int, ...]]:
    found: dict[str, list[int]] = {}
    for m in PLACEHOLDER.finditer(text):
        name = m.group("braced")
        if name in names:
            line = text.count("\n", 0, m.start()) + 1
            if line not in found.setdefault(name, []):
                found[name].append(line)
    return {n: tuple(v) for n, v in found.items()}


def load(
    config_path: Path,
    defines: list[str],
    *,
    ask: AskFn | None = None,
    forget: tuple[str, ...] = (),
    reprompt: bool = False,
) -> Loaded:
    """Read `config_path`, substitute its variables, and validate it.

    Each variable is resolved ``-D`` -> stored -> `ask` -> error; see
    `scut.variables`.  `ask(names, context, defaults)` gets the missing names in
    file order and, per name, (``file:line``, that line) where it is first used;
    it returns a value for every name, or raises `CannotAsk`.  `forget` names
    stored values to ignore.  With `reprompt`, every stored value is asked again,
    offered as the default.  This is `Plan.resolve`, the line prompts, then `Plan.apply`.
    """
    plan = Plan.resolve(config_path, defines, forget=forget, reprompt=reprompt)
    plan.log_caveats()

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
    return plan.apply(prompted)


# `[slurm]` and `[resource_limits]` are not here: a campaign that only runs
# locally needs neither.  `scut build` asks for them on a machine with Slurm,
# and `scut submit` always does (`submit.slurm.missing_keys`).
REQUIRED_SECTIONS = ("experiment_root", "input", "program")


def validate(cfg: dict[str, Any], config_path: Path | str) -> Config:
    """The one place a ``tomllib`` dict becomes a `Config`; dies if it can't."""
    for key in REQUIRED_SECTIONS:
        if key not in cfg:
            raise ScutError(f"{config_path} has no {key!r} — required")

    for pname, pcfg in cfg["program"].items():
        if "command" not in pcfg:
            raise ScutError(f"[program.{pname}] has no `command`")
        if not isinstance(pcfg["command"], list):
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

    _check_resource_limits(cfg.get("resource_limits", {}))
    factors = {name: factor_spec(name, raw) for name, raw in cfg.get("factors", {}).items()}
    _check_table_references(factors, cfg["program"])
    _check_hook_placeholders(cfg["program"])

    return Config(
        experiment_root=cfg["experiment_root"],
        inputs={name: list(icfg["arguments"]) for name, icfg in cfg["input"].items()},
        programs={name: program_spec(pcfg) for name, pcfg in cfg["program"].items()},
        slurm=cfg.get("slurm", {}),
        resource_limits=cfg.get("resource_limits", {}),
        factors=factors,
        dependencies={
            name: dependency_spec(name, dcfg) for name, dcfg in cfg.get("dependency", {}).items()
        },
        postprocess=postprocess_table(cfg.get("postprocess", {})),
    )


RESOURCE_LIMIT_KEYS = ("time_limit_minutes", "cpus", "mem_per_cpu", "gpus")


def _check_resource_limits(raw: dict[str, Any]) -> None:
    """The optional ``gpus``, and a warning for keys scut does not read.

    A warning, not a refusal: campaigns built with a stray key still submit.
    But ``gpu = 1`` must not pass silently and leave the tasks without one.
    """
    if "gpus" in raw:
        _positive_int("[resource_limits]", "gpus", raw["gpus"])
    unknown = sorted(set(raw) - set(RESOURCE_LIMIT_KEYS))
    if unknown:
        logger.warning(
            f"[resource_limits] has key(s) scut does not read, {', '.join(unknown)}: "
            f"they ask Slurm for nothing (known: {', '.join(RESOURCE_LIMIT_KEYS)})"
        )


def factor_spec(fname: str, raw: object) -> Factor:
    """One entry of ``[factors]``, checked.  TOML gives one of two shapes::

    [factors]
    seed = [1, 2]               # an array: a ListFactor

    [factors.lifting]           # a table: a TableFactor
    base = []
    lift = ["-n", "5"]
    """
    match raw:
        case list() if raw:
            return list_factor(fname, raw)
        case dict():
            return table_factor(fname, raw)
        case _:
            raise ScutError(
                f"[factors].{fname} must be a non-empty list of levels, "
                f"or a [factors.{fname}] table of named levels"
            )


def list_factor(fname: str, levels: list[object]) -> ListFactor:
    """``name = [...]``: each level goes into a run dir name, via ``str()``,
    so it must be a plain value; an array or a table there would name a dir
    after its Python ``repr``, and a date would not survive ``tasks.json``."""
    values: list[FactorValue] = []
    for level in levels:
        if not isinstance(level, str | int | float | bool):
            raise ScutError(
                f"[factors].{fname} level {level!r} must be a string, number or "
                f"boolean; for a level of several tokens, use a [factors.{fname}] table"
            )
        values.append(level)
    return ListFactor(levels=values)


#: A level name becomes a path component of every run dir of its arm.
LEVEL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def table_factor(fname: str, table: dict[str, object]) -> TableFactor:
    """``[factors.<name>]``: level name -> the tokens it contributes.

    The name is the level's identity (see `TableFactor`), so it must be safe
    as a path component; a name starting with ``-`` or ``.`` would read as a
    flag or hide the dir.
    """
    where = f"[factors.{fname}]"
    if not table:
        raise ScutError(f"{where} must name at least one level")
    tokens: dict[str, Tokens] = {}
    for level, value in table.items():
        if not LEVEL_NAME.fullmatch(level):
            raise ScutError(
                f"{where} level {level!r} is not usable as a run dir name: use letters, "
                f"digits, `_`, `.` and `-`, not starting with `-` or `.`"
            )
        if not (isinstance(value, list) and all(isinstance(t, str) for t in value)):
            raise ScutError(
                f"{where}.{level} must be a list of command tokens (strings), possibly empty"
            )
        tokens[level] = list(value)
    return TableFactor(tokens=tokens)


def _check_table_references(factors: dict[str, Factor], programs: dict[str, Any]) -> None:
    """A table factor's level is spliced in as whole tokens, so it may only
    stand alone in a token; and its own tokens are final.

    Inside a larger token (``"--x=${lifting}"``) there is no single right way
    to join several tokens into one, and `fill` would otherwise
    substitute the level's *name* there without a word.  A level that refers to
    a factor or a per-task placeholder is refused to keep one level of
    indirection: allowing it later is additive, forbidding it later would not be.
    """
    per_task = set(factors) | set(TASK_PLACEHOLDERS)
    tables = {n: f for n, f in factors.items() if isinstance(f, TableFactor)}
    for fname, table in tables.items():
        for level, tokens in table.tokens.items():
            for tok in tokens:
                used = sorted(set(_placeholders(tok)) & per_task)
                if used:
                    raise ScutError(
                        f"[factors.{fname}].{level} token {tok!r} refers to ${{{used[0]}}}; "
                        f"a level's tokens are fixed when the config is read, and may "
                        f"only use -D variables"
                    )
    for pname, pcfg in programs.items():
        for tok in pcfg["command"]:
            if not isinstance(tok, str):
                continue
            for fname in _placeholders(tok):
                alone = f"${{{fname}}}"
                if fname in tables and tok != alone:
                    raise ScutError(
                        f"[program.{pname}] token {tok!r} uses the table factor "
                        f"{alone} inside a larger token; its levels are lists of "
                        f"tokens, so it must be a token of its own: {alone!r}"
                    )


def _check_hook_placeholders(programs: dict[str, Any]) -> None:
    """The hook's placeholders mean nothing to a task, and a task's command is
    only filled in for the names it knows, so one used there would reach the
    program as the literal ``${tasks_json}``: refuse it instead."""
    for pname, pcfg in programs.items():
        for tok in pcfg["command"]:
            if not isinstance(tok, str):
                continue
            used = [n for n in _placeholders(tok) if n in POSTPROCESS_PLACEHOLDERS]
            if used:
                raise ScutError(
                    f"[program.{pname}] token {tok!r} uses ${{{used[0]}}}, which only "
                    f"[postprocess].command is given"
                )


def _placeholders(token: str) -> list[str]:
    """The ``${name}`` in `token` (not ``$$``-escaped ones)."""
    return [m.group("braced") for m in PLACEHOLDER.finditer(token) if m.group("braced")]


DEPENDENCY_KEYS = ("git", "file", "command", "expect")
#: What a halt record calls scut's own files: the wrapper, and the code
#: ``run_one`` runs on a node (`scut.halt`).  A declared dependency of the same
#: name would make a halt ambiguous.
SCUT_WRAPPER, SCUT_ITSELF = "scut-wrapper", "scut"


def dependency_spec(name: str, dcfg: Any) -> DependencySpec:
    """One ``[dependency.<name>]``, checked; see `scut.dependencies` for what each key records."""
    where = f"[dependency.{name}]"
    if name in (SCUT_WRAPPER, SCUT_ITSELF):
        raise ScutError(f"{where}: {name!r} is what scut calls its own files; choose another name")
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


POSTPROCESS_KEYS = (
    "summary",
    "command",
    "time_limit_minutes",
    "cpus",
    "mem_per_cpu",
    "partition",
    "gpus",
)
#: Keys that only mean something with a ``command``.  ``cpus`` is the job's,
#: and also says how many outcomes the summary reads at once.
COMMAND_KEYS = ("time_limit_minutes", "mem_per_cpu", "gpus")


def postprocess_table(raw: Any) -> PostprocessTable | None:
    """``[postprocess]``, checked; ``{}`` when the config has none.  -> None if it
    turns the summary off and names no command: nothing runs at the end.

    The summary is on unless ``summary = false``.  ``cpus`` is the job's, with
    or without a command; the summary reads as many outcomes at once as the
    job has CPUs, so it is parallel only when asked to be.  A command's time has no
    default: a hook runs for as long as the analysis takes, and a guess that
    is too short kills it at the end, which is the worst moment.
    """
    where = "[postprocess]"
    if not isinstance(raw, dict):
        raise ScutError(f"{where} must be a table")
    unknown = sorted(set(raw) - set(POSTPROCESS_KEYS))
    if unknown:
        raise ScutError(f"{where} has unknown key(s) {unknown}; known: {list(POSTPROCESS_KEYS)}")
    summary = raw.get("summary", True)
    if not isinstance(summary, bool):
        raise ScutError(f"{where}.summary must be true or false")
    table: PostprocessTable = {"summary": summary}
    _job_keys(where, raw, table)
    if "command" not in raw:
        given = [k for k in COMMAND_KEYS if k in raw]
        if given:
            raise ScutError(f"{where} sets {given} but has no `command` for them to apply to")
        return table if summary else None
    command = raw["command"]
    if not (
        isinstance(command, list) and command and all(isinstance(t, str) and t for t in command)
    ):
        raise ScutError(
            f"{where}.command must be a non-empty list of tokens, not a string — "
            f"scut never runs anything through a shell"
        )
    if not summary and any("summary_json" in _placeholders(t) for t in command):
        raise ScutError(f"{where}.command uses ${{summary_json}}, but `summary = false`")
    if "time_limit_minutes" not in raw:
        raise ScutError(f"{where} has no `time_limit_minutes`: say how long the hook may run")
    table["command"] = list(command)
    table["time_limit_minutes"] = _positive_int(
        where, "time_limit_minutes", raw["time_limit_minutes"]
    )
    if "mem_per_cpu" in raw:
        table["mem_per_cpu"] = _positive_int(where, "mem_per_cpu", raw["mem_per_cpu"])
    if "gpus" in raw:
        table["gpus"] = _positive_int(where, "gpus", raw["gpus"])
    return table


def _job_keys(where: str, raw: dict[str, Any], table: PostprocessTable) -> None:
    """What the hook's job asks for with or without a command, into `table`."""
    if "cpus" in raw:
        table["cpus"] = _positive_int(where, "cpus", raw["cpus"])
    if "partition" in raw:
        if not (isinstance(raw["partition"], str) and raw["partition"]):
            raise ScutError(f"{where}.partition must be a non-empty string")
        table["partition"] = raw["partition"]


def _positive_int(where: str, key: str, value: Any) -> int:
    """`value`, if it is a whole number of at least 1 (TOML's ``true`` is not)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ScutError(f"{where}.{key} must be a positive whole number")
    return value


def program_spec(pcfg: dict[str, Any]) -> ProgramSpec:
    """One ``[program.<name>]``, with its defaults filled in."""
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
    )


class Refusal(Exception):  # noqa: N818 -- a refusal is not an error; see docstring
    """A request scut will not carry out, with what to do instead.

    Separate from `ScutError` so that ``--json`` callers get the remedy as a
    field instead of having to scrape it from a log line.
    """

    def __init__(self, message: str, remedy: str | None = None):
        super().__init__(message)
        self.message, self.remedy = message, remedy
