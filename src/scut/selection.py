"""Which tasks of a campaign someone means: a state and a filter.

The viewer's table shows a selection, and an archive holds one (`scut.archive`),
so this lives outside `scut.tui`: it needs a snapshot's tasks and no terminal.

What can be filtered on follows the viewer's columns: every column that names a
task (``program``, one per factor, ``set``, ``run``) is a key, as are ``state``
and ``node``; ``arm`` and ``input`` are the joined forms of the first two groups.
The keys that depend on the campaign are its factors (`factor_names`).  A factor
may be called like a built-in key, which then keeps its meaning; ``factor.set=``
reaches the factor.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass

from scut.snapshot.model import TaskView

#: The state tabs above the viewer's task table, in order; ``all`` shows every task.
STATE_FILTERS = ("all", "failed", "missing", "running", "queued", "pending", "done", "aborted")

#: ``key=pattern`` in a filter: which field of a `TaskView` it matches.  Every
#: campaign has these; `factor_names` gives the rest.
FILTER_KEYS: dict[str, Callable[[TaskView], str]] = {
    "arm": lambda v: str(v.arm),
    "state": lambda v: v.state,
    "program": lambda v: v.arm.program,
    "input": lambda v: v.input,
    "set": lambda v: v.input_set,
    "run": lambda v: v.run_name,
    "node": lambda v: v.node,
}

#: Names a factor whatever it is called: ``factor.node=x`` is the factor, not the node.
FACTOR_PREFIX = "factor."


def factor_names(views: Iterable[TaskView]) -> tuple[str, ...]:
    """The campaign's factors, in the config's order.

    Read off the arms rather than a config: the viewer has only ``tasks.json``,
    and a campaign extended with new arms may have gained a factor.  Distinct
    arms are few, tasks may be 10^5.
    """
    names: dict[str, None] = {}
    for arm in dict.fromkeys(v.arm for v in views):
        names.update(dict.fromkeys(k for k, _ in arm.levels))
    return tuple(names)


def _value(v: TaskView, key: str) -> str:
    """What `key` is for `v`; a factor its arm does not have is blank, as in the table."""
    if get := FILTER_KEYS.get(key):
        return get(v)
    return dict(v.arm.levels).get(key.removeprefix(FACTOR_PREFIX), "")


def _matches(v: TaskView, key: str, pattern: str) -> bool:
    # Only states have alternatives: none contains a "|", while a level or a
    # file name may.
    patterns = pattern.split("|") if key == "state" else [pattern]
    return any(fnmatch.fnmatchcase(_value(v, key), p) for p in patterns)


@dataclass(frozen=True, slots=True)
class TaskSelection:
    """Which tasks: the viewer's state tab and what is typed after ``/``.

    A predicate on tasks: ``[v for v in tasks if selection(v)]``.
    """

    #: The state tab (`STATE_FILTERS`); ``all`` keeps every state.
    state: str = "all"
    #: ``(key, glob)`` of every ``key=glob`` typed; each must match its field.
    fields: tuple[tuple[str, str], ...] = ()
    #: Every other word typed; each must be in the task id.
    words: tuple[str, ...] = ()
    #: Typed keys that name no column, to say so rather than match nothing.
    unknown: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str, state: str = "all", factors: Collection[str] = ()) -> TaskSelection:
        """``arm=alpha/* seed=1 state=failed|killed i0017`` -> a `TaskSelection`.

        Patterns are shell globs.  `factors` are the campaign's (`factor_names`):
        each is a key, under its name and under ``factor.<name>``.
        """
        keys = {*FILTER_KEYS, *factors, *(FACTOR_PREFIX + f for f in factors)}
        fields, words, unknown = [], [], []
        for token in text.split():
            key, eq, pattern = token.partition("=")
            if not eq:
                words.append(token)
            elif key in keys:
                fields.append((key, pattern))
            else:
                unknown.append(key)
        return cls(state, tuple(fields), tuple(words), tuple(unknown))

    @property
    def hint(self) -> str | None:
        """What a ``state=`` filter may be leaving out without the user meaning to.

        The "failed" tab takes killed tasks too, but ``state=`` compares exactly.
        """
        for key, pattern in self.fields:
            named = {"failed", "killed"} & set(pattern.split("|"))
            if key == "state" and len(named) == 1:
                (one,) = named
                other = "killed" if one == "failed" else "failed"
                return f"state={one} leaves out {other} tasks; state=failed|killed takes both"
        return None

    def __call__(self, v: TaskView) -> bool:
        # "failed" also means "killed": both ended badly, and both want a look.
        wanted = {self.state, "killed"} if self.state == "failed" else {self.state}
        if self.state != "all" and v.state not in wanted:
            return False
        return all(_matches(v, key, pattern) for key, pattern in self.fields) and all(
            w in v.id for w in self.words
        )
