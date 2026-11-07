==================
Chaining campaigns
==================

When campaign A makes one file per task and campaign B runs over those files:

.. code-block:: bash

   scut collect A/tasks.json --product model.fzn --into corpus/ --suffix .fzn
   scut build certify.toml -Dcorpus=$PWD/corpus --extend B/tasks.json
   scut submit B/tasks.json

Repeat the three as A makes progress. Each B task runs once, and the corpus stays one
campaign.

- ``scut collect`` places every ``produced`` task's product at
  ``DIR/<run name><suffix>``. The run name is the task id, minus the program and the variant
  when the campaign has only one of each, so ``a/PSP7.dzn`` and ``b/PSP7.dzn`` stay
  ``cases/a/PSP7.fzn`` and ``cases/b/PSP7.fzn`` (:ref:`invariant 2 <invariants>`). It is safe while A runs, since
  ``produced`` is decided after exit. It is idempotent: a target with the same content is
  skipped, and one with different content (a rerun changed something someone may already
  have consumed) is a refusal unless you pass ``--replace``. ``--link hard|sym|copy`` (default
  ``hard``). ``--json`` reports ``{collected, skipped, not_produced: [...]}``, where
  ``not_produced`` lists the inputs that never made it, with their exit codes.
- ``scut build --extend TASKS`` rebuilds the task list and appends only the tasks that are
  new (identity: program, factor values, input file), as ``pending``. Existing tasks keep their
  id, status, run dir and history. The campaign keeps its number, and ``tasks.json`` gains an
  ``extensions`` log. It **refuses** if any existing task would change (its command, parser,
  products, run dir...), or if one disappeared. A ``-D`` change that only widens a glob
  passes; extending is for more inputs, not a different experiment. It also refuses **new
  arms of existing inputs** (a new factor level or program) unless you pass
  ``--allow-new-arms``: they would run at another time on other nodes than the old arms, which
  is the confound :ref:`invariant 1 <invariants>` exists to prevent.
