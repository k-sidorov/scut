=====================
Variables per cluster
=====================

A config names everything that differs between machines as a ``${variable}``,
and each machine supplies its own values with ``-D`` at build time. The same
``sweep.toml``, committed once, then builds on any cluster:

.. code-block:: toml

   experiment_root = "${scratch}/experiments"

   [input.set_a]
   arguments = ["path|${data}/instances/**/*.dzn"]

   [program.solver]
   command = ["${here}/bin/solver", "--seed=${seed}", "${input}"]

   [slurm]
   experiment_name = "solver-cmp"
   partition = "${partition}"
   account = "${account}"

   [resource_limits]
   time_limit_minutes = 40
   cpus = 1
   mem_per_cpu = 4000

Substitution is textual and happens before the TOML is read, so a variable
can stand anywhere a value can. A value typed at the prompt is remembered
beside the config (``.scut/variables.toml``) on that machine; ``-D`` always
wins and is never remembered.

.. tab-set::
   :sync-group: cluster

   .. tab-item:: DelftBlue
      :sync: delftblue

      .. code-block:: bash

         module load 2026 cpu python
         scut build sweep.toml \
           -Dhere=$PWD \
           -Dscratch=/scratch/$USER \
           -Ddata=/scratch/$USER/data \
           -Dpartition=compute-p2 \
           -Daccount=research-<faculty>-<department>

      ``/scratch`` is cleared regularly: copy what you keep (``scut
      collect``, ``nodes.tsv``) elsewhere once a campaign is done.

   .. tab-item:: Monash M3
      :sync: m3

      .. code-block:: bash

         scut build sweep.toml \
           -Dhere=$PWD \
           -Dscratch=/scratch2/nq46/$USER \
           -Ddata=/projects/nq46/data \
           -Dpartition=comp \
           -Daccount=nq46

      If timings are compared and ``scut doctor`` shows more than one CPU
      type in the partition, add a ``constraint`` to ``[slurm]`` on this
      cluster (see :doc:`timing`):

      .. code-block:: toml

         [slurm]
         constraint = "amd"

      ``/scratch2`` is not backed up; ``/projects`` is.

The build form
--------------

With the ``tui`` extra installed (:doc:`install`), the prompt is a **form** instead: every
variable on one screen, in file order, under your shell prompt. ``-D`` values are shown
locked, remembered ones filled in (a path that has gone is flagged), missing ones empty.
Tab completes paths as a shell does: it extends what is typed as far as it can, lists what
remains under the field, and then goes through that list (Shift+Tab: backwards). Typing
narrows the list, Enter keeps the path shown, Esc puts back what you typed.
Under each variable is the first line that uses it; ^T (or a click)
shows every one, ^O does so for all variables at once. A form taller than the terminal
scrolls its variables, keeping the counts below in view.

Below the variables, as you type: each ``[input.*]`` glob with the files it matches (or the
variable it waits for), the arms, and the tasks they make. The task count appears as soon as
the globs are filled, marked "if it builds" until every value is in, since a value such as a
solver's path decides whether the build works, not its size.

Each ``[dependency.*]`` is checked as soon as its values are in, by the rules the build
applies: a work tree's branch and commit, whether it is at its ``expect``, and whether it is
dirty (a refusal to come, or a warning with ``--allow-dirty``); whether a ``file`` is there
and executable, and a ``command`` on ``PATH``. So is each program's first token, which every
task starts, and the first token of the ``[postprocess]`` command, if the config has one,
which the campaign runs when it has ended (:doc:`postprocess`); the row says so too when the
summary is on. Nothing is hashed or run until you build.

Below, the form is first given a checkout that is one commit past the expected tag and has an
uncommitted edit. It says both, and is then given a clean checkout, which builds.

.. raw:: html

   <video controls muted playsinline preload="metadata" style="width: 100%"
          aria-label="The build form refusing a dirty checkout, then building from a clean one">
     <source src="_static/build-form.mp4" type="video/mp4">
   </video>

Esc aborts and remembers nothing. After the build it prints the equivalent
``scut build ... -D...`` command, which builds the same without asking. ``-i`` shows the form
even when nothing is missing, to review the remembered values; ``SCUT_NO_TUI=1`` keeps the
line prompts.

``tasks.json`` records each variable's value and where it came from
(``variable_sources``: ``define``, ``stored`` or ``prompt``), so a campaign
says how it was built on which machine.
