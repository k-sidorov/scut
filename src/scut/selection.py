"""Which tasks of a campaign someone means: a state and a filter.

The viewer's table shows a selection, and an archive holds one (`scut.archive`),
so this lives outside `scut.tui`: it needs a snapshot's tasks and no terminal.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable
from dataclasses import dataclass

from scut.snapshot.model import TaskView

#: The state tabs above the viewer's task table, in order; ``all`` shows every task.
STATE_FILTERS = ("all", "failed", "missing", "running", "queued", "pending", "done", "aborted")

#: ``key=pattern`` in a filter: which field of a `TaskView` it matches.
FILTER_KEYS: dict[str, Callable[[TaskView], str]] = {
    "arm": lambda v: str(v.arm),
    "state": lambda v: v.state,
    "input": lambda v: v.input,
    "set": lambda v: v.input_set,
    "node": lambda v: v.node,
}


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
    #: Typed keys that are not in `FILTER_KEYS`, to say so rather than match nothing.
    unknown: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str, state: str = "all") -> TaskSelection:
        """``arm=alpha/* state=failed i0017`` -> a `TaskSelection`.  Patterns are shell globs."""
        fields, words, unknown = [], [], []
        for token in text.split():
            key, eq, pattern = token.partition("=")
            if not eq:
                words.append(token)
            elif key in FILTER_KEYS:
                fields.append((key, pattern))
            else:
                unknown.append(key)
        return cls(state, tuple(fields), tuple(words), tuple(unknown))

    def __call__(self, v: TaskView) -> bool:
        # "failed" also means "killed": both ended badly, and both want a look.
        wanted = {self.state, "killed"} if self.state == "failed" else {self.state}
        if self.state != "all" and v.state not in wanted:
            return False
        return all(
            fnmatch.fnmatchcase(FILTER_KEYS[key](v), pattern) for key, pattern in self.fields
        ) and all(w in v.id for w in self.words)
