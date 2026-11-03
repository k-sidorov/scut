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

``tasks.json`` records each variable's value and where it came from
(``variable_sources``: ``define``, ``stored`` or ``prompt``), so a campaign
says how it was built on which machine.
