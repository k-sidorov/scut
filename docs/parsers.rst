================
Writing a parser
================

A run's stdout and stderr are streamed live to a parser module of yours, which turns them
into ``events/events-<ts>.jsonl`` — the run's time series. Four optional hooks, all free to be
absent:

.. code-block:: python

   def on_start(ctx):
       ctx.emit({"type": "meta", "parser": "mine"})


   def on_stdout(ctx, line): ...
   def on_stderr(ctx, line): ...
   def on_exit(ctx, code):
       ctx.emit({"type": "meta", "exit": code})

``ctx.emit(dict)`` appends one JSON object and **flushes**, stamping it with ``_ts_us``: when it
was emitted, in integer microseconds since the Unix epoch. Integers, because a JSON reader may
parse a float into less precision than was written; microseconds, because the clock cannot be
trusted to the nanosecond, as reading it takes tens of nanoseconds itself. The stock parser's
``log_time_us``, when the program logged the line, is the same. ``ctx.start_time_us`` is when the
run's ``Context`` was made, and names the events file in whole seconds;
``ctx.run_dir`` is the run's directory; ``ctx.state`` is yours to put anything in. Parsers are
experiment-specific by nature, so yours lives in your repo — ``scut.parsers.loguru_evt``
ships as a working starting point to copy. The hooks and their arguments are described, with
types, by ``scut.wrap.Parser``.

**A parser runs where the wrapper runs:** under the compute node's ``python3``, which must be
**3.9 or newer**, with the standard library only. On a cluster whose system Python is older,
``module load`` a newer one before ``scut build``; the build records the interpreter it found.

Two things about how parsers are loaded, both of which exist because getting them wrong
cost real time:

- **A parser can import its siblings.** The parser's own directory goes on ``sys.path``, and
  the module is named after its file, so two parsers can share a module instead of each
  carrying its own copy of the ``| EVT`` contract — the copies drift.
- **Keep per-run state on the context, never at module level** (``ctx.state``). ``scut replay --root`` loads
  the parser module *once* and reuses it for every run in the sweep; module-level state
  carries run 1's counters into run 2. A ``Context`` is built per run, so hanging state off
  it makes the isolation structural rather than a reset you have to remember.

The convention it implements, which is worth keeping: **your program logs a one-line JSON
payload behind a marker, and the parser lifts it out verbatim.**

.. code-block:: python

   from scut.events import emit_event

   emit_event({"type": "result", "objective": 42})  # -> "... | EVT {"type":"result",...}"

Nothing downstream then depends on the wording of your log messages. Matching on prose is
what made the previous generation of parsers go stale every time a line was reworded.
``emit_event`` uses ``loguru`` when it is installed and falls back to stderr when it is not, so
adopting the convention does not mean adopting the dependency.

Re-parsing costs nothing and needs no re-run: ``scut replay --parser new.py --root experiments/latest`` rebuilds every event file from the captured output.
