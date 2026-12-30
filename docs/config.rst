================
Writing a config
================

One ``[program]`` block plus a ``[factors]`` table is a full factorial. Nothing here mentions
the wrapper, job arrays, or ``sbatch``:

.. code-block:: toml

   experiment_root = "${here}/experiments"

   [input.instances]
   arguments = ["solve", "path|${here}/inputs/**/*.json"]

   [factors]
   seed   = [1, 2]
   solver = ["cbc", "scip"]

   [program.run]
   command     = ["python3", "${here}/prog.py", "--solver", "${solver}", "--seed", "${seed}"]
   parser      = "${here}/parsers/mine.py"   # optional
   redirect    = true                        # optional, default true
   output_envs = false                       # optional, default false: dump env.txt per run
   products    = ["result.json"]             # optional: files the run must leave in its run dir

   [slurm]
   experiment_name = "demo"
   partition = "compute-p2"
   account = "my-account"    # optional: without it, Slurm charges your default account
   constraint = "amd"        # optional: sbatch --constraint, e.g. one CPU type on a mixed partition
   qos = "normal"            # optional: sbatch --qos, where the default QOS is not the one to use
   array_size = 1000         # optional: tasks per array (the default); see "scut and Slurm"
   # max_running = 16        # optional: tasks running at once; 8 for GPU campaigns

   [resource_limits]
   time_limit_minutes = 40
   cpus = 1
   mem_per_cpu = 8000
   # gpus = 1                # optional: GPUs per task, sbatch --gpus-per-task

- ``[slurm]`` and ``[resource_limits]`` are optional for a campaign that only runs locally
  (:doc:`local`). Anything submitted to Slurm needs ``experiment_name`` and ``partition`` in
  the first and all three keys of the second. On a machine with Slurm, ``scut build`` refuses
  a config that lacks them; a campaign built elsewhere is refused at ``scut submit`` instead,
  and the fix is to add them and build again.

- ``[slurm] max_running`` caps how many of the campaign's tasks run at once. It becomes
  the ``%N`` of ``--array``, which holds within one array only, so under a cap each array
  also waits for the one before it: slots idle while an array's last tasks finish. A
  campaign that sets ``gpus`` and no ``max_running`` runs at most 8 tasks at once, so that
  it does not take a whole GPU partition; set a number to change it. CPU campaigns have no
  cap unless they set one (each array still runs at most 256 tasks at once).
- ``gpus`` asks Slurm for that many GPUs for each task (``--gpus-per-task``; DelftBlue
  rejects ``--gres`` and ``--gpus``, :doc:`clusters/delftblue`). Leave it out for CPU tasks.
  A key of ``[resource_limits]`` that scut does not read asks for nothing, and ``build``
  says which. A local run of GPU tasks takes ``--jobs 1`` only, since scut assigns no
  devices and two tasks would share one.

- ``${name}`` is filled from ``-Dname=value`` at build time. Anything left unfilled is
  **asked for** when ``build`` runs in a terminal, one variable at a time, with tab-completion
  for paths (see below).

- Factor names (``${solver}``) and the per-task placeholders ``${input}``, ``${kind}``,
  ``${name}`` are resolved once per task instead.

- Only the braced ``${name}`` is a placeholder. A bare ``$`` is literal, so ``"{print $1}"`` for
  awk or ``"echo $HOME"`` for ``sh -c`` reach the program unchanged, and comments are never
  read, so a header may mention ``$EXPERIMENT_RUN_DIR`` or ``${name}`` freely. For a literal
  ``${``, write ``$${``.

- If ``command`` never mentions ``${input}``, the input's kind and path are **appended** to it.

- **The rightmost factor varies fastest**, so put the factor whose levels you want compared
  last: its levels then land adjacent in the array, sharing a submission and a node pool.

- A level that is **several tokens, or none**, is a table factor: name each level, and give
  it the tokens it contributes. A token that is exactly ``${lifting}`` is replaced by them:

  .. code-block:: toml

     [factors.lifting]
     base      = []                                    # flag absent
     lift      = ["-n", "5"]
     lift-cp26 = ["-n", "5", "--cp26-lifting-behavior"]

     [program.run]
     command = ["python3", "${here}/prog.py", "${lifting}", "--seed", "${seed}"]

  The level's *name* is what goes into the run dir (``seed=1+lifting=lift-cp26``) and each
  task's ``factors``; ``tasks.json`` records what each name meant under ``level_tokens``. Names
  are letters, digits, ``_``, ``.`` and ``-``, not starting with ``-`` or ``.``. A table factor must
  be a token of its own (``"--x=${lifting}"`` is refused), and its levels may use ``-D``
  variables but not other factors or ``${input}``. List and table factors combine alike, in
  file order. Reach for this before writing one ``[program]`` per cell: a flag fixed in
  eleven copies and missed in the twelfth is a confound ``scut plan`` will not show you.

- ``command`` is a token list. ``scut`` never runs anything through a shell.

- ``products`` are paths relative to the run dir (``$EXPERIMENT_RUN_DIR``). A task is
  ``produced`` when it exited 0, was not signalled, and left every product non-empty.
  That is a field next to ``status``, not a status: a task can be ``done`` without being
  ``produced`` (it exited cleanly without its file, say a timeout reported as data), but never
  the reverse. ``scut status`` counts it.

A script for when it is done
----------------------------

Every campaign ends with a summary, ``summary.json``: every task's outcome in one file, written
by one more Slurm job (or after the last task of a local run). ``[postprocess]`` can add a
command that runs after it, instead of you running it by hand on a login node, give the job
more CPUs, or turn the summary off (``summary = false``). See :doc:`postprocess`.

Variables you'd rather not retype
---------------------------------

Each ``${name}`` is resolved in this order: ``-D``, then a remembered value, then a prompt, then an error.

- A value you *type at the prompt* is remembered in ``.scut/variables.toml`` beside the
  config, in a table per config file. A typed relative path that exists is stored as an
  absolute path. ``.scut/`` gitignores itself, so you don't need to edit your own ``.gitignore``.
- ``-D`` always wins and is **never** remembered. It is an explicit one-off override.
- Every remembered value that is used is logged (``using stored data=...``). A remembered
  absolute path that no longer exists is a **warning**: this is how a moved dataset shows up
  before it reaches 6 000 tasks. ``tasks.json`` records each variable's source under
  ``variable_sources`` (``define`` / ``stored`` / ``prompt``).
- ``--reprompt`` asks for every remembered value again, offering it as the default: press
  Enter to keep it, or edit it in place. ``--forget NAME`` asks for one value from scratch.
  ``--no-input`` never prompts. No terminal at all (a batch job, CI) also means no prompt.
  The error then lists every missing name.
- What you typed is remembered when the build succeeds or is **refused** (a dirty or
  mismatched dependency, an extension that would change a task), but not when it fails with
  an error, so a typo that globbed 0 files is not kept. After a refusal, fix its cause and
  run ``scut build --reprompt``: confirm the paths, correct the value that was wrong.
