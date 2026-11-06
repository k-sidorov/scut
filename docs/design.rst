======
Design
======

Why scut exists, what it refuses to get wrong, and why it is not one of the
tools that come close.

.. _why-not:

Why it exists, and why not something else
=========================================

It grew out of a pile of scripts written after `gourd
<https://github.com/ConSol-Lab/gourd>`__ (ConSol-Lab), which did this job well,
stopped being maintained (its last commit is from June 2025). scut is the same
shape, quite a bit smaller, and this time the parts that matter have tests.

Three maintained tools come close enough that the question comes up, and each
is the better choice somewhere:

.. list-table::
   :header-rows: 1
   :widths: 15 40 45

   * - Tool
     - Better than scut at
     - Why not here
   * - `mzn-bench <https://github.com/MiniZinc/mzn-bench>`__
     - MiniZinc benchmarking end to end: solver configurations, result
       collection and checking, reports
     - MiniZinc only; no quota-aware splitting of a large campaign
   * - `Row <https://row.readthedocs.io/>`__
     - the workflow model: products, idempotent completion, extending sweeps
     - no job arrays, so few submissions *or* high concurrency, never both
   * - `copperbench <https://github.com/tlyphed/copperbench>`__
     - measurement: runtimes that do not depend on what else the node is doing
     - that needs the cluster set up for it; without it, its run order
       confounds arm with time
   * - gourd
     - (nothing any more)
     - unmaintained

Why not mzn-bench?
------------------

`mzn-bench <https://github.com/MiniZinc/mzn-bench>`__, by Jip J. Dekker, is the
tool to use for a MiniZinc benchmark, and it got several things right before
scut existed. It submits **instance-major** job arrays (the configurations vary
fastest, so those compared on an instance are adjacent), and, by default, the
scheduling process replaces itself with ``sbatch``, so no driver is left
running on the login node. Instance-major order is not scut's idea; scut
adopted it after learning the hard way what the other order costs
(:ref:`invariant 1 <invariants>`). mzn-bench also collects, checks and reports
results (``collect-objectives``, ``check-solutions``, ``report-status``, ...),
which scut leaves to you.

Where they differ:

- mzn-bench runs MiniZinc models through MiniZinc Python. scut runs any
  command, with any parser of its output, which is what a campaign over a
  non-MiniZinc solver or a learned heuristic needs.
- mzn-bench submits one array of every task. scut reads the submit quota from
  the QOS that applies to you, submits as many whole per-input blocks as fit,
  and is run again for the rest.
- On mixed hardware, mzn-bench's README advises "Do not mix CPU types in one
  experiment: they give different times", and suggests passing a
  ``constraint`` to ``sbatch``. scut takes the same ``constraint``, and also
  records each node's features in ``scut nodes``, warning when a campaign ran
  on more than one kind (:doc:`timing`), so that a mix is visible after the
  fact.

For a MiniZinc-only study whose array fits the quota, use mzn-bench.

Why not Row?
------------

`Row <https://row.readthedocs.io/>`__ (glotzerlab) is the obvious question to ask here. It is
a mature, actively maintained Rust CLI for exactly this problem — a workspace of
directories each carrying a JSON value, *actions* applying commands to *groups* of them,
a directory *completed* when the action's declared products exist. It is a better workflow
model than this one in almost every respect except the single one our throughput depends
on, and it was evaluated properly before ``scut`` was written.

**Row has no job arrays; it submits one sbatch job per group.** That welds two
quantities together that we need apart. The workload here is thousands of one-CPU,
five-minute tasks — the shape that backfills best on a contended cluster — and the way to
run it is ten arrays of a thousand: ten submission records, ten thousand independently
schedulable units. Row reaches either few submissions *or* high concurrency, never both:

.. list-table::
   :header-rows: 1

   * - Configuration
     - sbatch jobs
     - Concurrency
     - Wall-clock
   * - **Arrays (what scut does)**, 10 × 1 000
     - 10
     - backfill-limited
     - 10 000 × 5 min ÷ concurrency
   * - Row, ``maximum_size = 1``
     - 10 000
     - same
     - same, plus 15–80 min of sbatch round-trips
   * - Row, ``maximum_size = 200``
     - 50
     - 50
     - ~16.7 h (200 serial × 5 min)
   * - Row, size 48 + parallel driver
     - 208
     - 48 per job
     - fast per job; 48-CPU allocations queue badly

This is a property of Row's design, not a missing flag: a group *is* a job throughout, in
the completion epilogue and the per-directory job-id cache as much as in the scheduler.
``row submit -n <N>`` handles quota *management* cleanly — better than ``scut submit`` does,
since eligibility is derived from products rather than a mutable status field — but it
does nothing for quota *efficiency*, and the deeper loss is backfill.

A hybrid was considered and declined too. ``row show directories --action run --eligible``
is a perfectly good seam: Row owns the workspace, values, products and state; ``scut`` owns
arrays and quota. The objection is not mechanism but **two models of what a task is**, with
us owning the impedance mismatch — and this project's two worst data losses (run
directories named by stem silently overwriting each other; a confounded submission order
voiding an entire ablation) were both joins between two representations that disagreed.

**What Row is better at, and we should steal:**

- *Completion is idempotent.* A directory is done when its products exist; everything else
  is eligible again next submit, so transient failures self-heal. ``scut`` sets a task to
  ``submitted``, and only a finished run's ``outcome.json`` (the sentinel, now stolen) moves it
  on. **A run whose wrapper was itself SIGKILLed, or lost to a node failure, still stays
  submitted forever and is never retried.**
- *Sweeps extend incrementally.* Add inputs, and only the new points run. Stolen in part:
  ``scut build --extend`` appends new inputs to a campaign, but refuses new arms of existing
  inputs by default (invariant 1).
- *The parameter point is the record, not the path.* ``scut`` is halfway there: ``tasks.json``
  carries each task's ``factors`` explicitly. A per-run statepoint beside ``argv.json`` would
  finish the job and make provenance independent of directory naming.
- *Blocking is declarative.* ``sort_by`` + ``split_by_sort_key`` puts an instance's arms in one
  job on one node by construction. ``scut`` approximates it by ordering (~81 % co-located)
  and measures the rest with ``scut nodes`` — adequate, and it costs nothing new.

**What would reopen this:** runs long enough that per-job overhead is negligible with only
tens of concurrent jobs; an array-emitting backend in Row (a fork or a substantial upstream
PR, not a config change); or a cluster quota model where array elements stop being the
efficient unit.

Why not copperbench?
--------------------

`copperbench <https://github.com/tlyphed/copperbench>`__ comes from Fichte, Geibinger, Hecher
and Schlögel, *Parallel Empirical Evaluations: Resilience despite Concurrency* (AAAI 2024).
It is the closest tool in purpose: it turns a list of configurations and a list of
instances into one Slurm job array, and wraps every run so that its runtime can be
trusted. Its answer to noisy neighbours is the right one wherever it is available:
**remove the noise.**

- The shared L3 cache is partitioned with Intel RDT (``resctrl``) from a Slurm prolog.
  Core requests are rounded up to whole memory lines. Each run gets the same slice of the
  memory hierarchy however busy the node is.
- The CPU frequency is fixed with ``--cpu-freq``. Each run goes through a patched
  ``runsolver`` (time and memory limits on the whole process tree) and ``perf stat``, with its
  inputs copied to ``/dev/shm`` first. Each run also records its node, CPU, kernel and cache
  mask.

The paper measures what this buys. Without partitioning, CDCL solvers ran up to ~20 %
slower at 24 per node, and their run-to-run spread grew 5–7×. With it, runtimes stopped
depending on the neighbours, at a fixed cost of 5–7 % and 8 runs per node on their
hardware. A runtime becomes a property of the solver, the instance and the partition, not
of what else the node was doing.

**That has to be set up by whoever runs the cluster.** Several pieces belong to the
cluster, not the user:

- the prolog;
- the ``resctrl`` groups;
- ``/opt/runsolver`` (patched) and ``/opt/clearcache``;
- a Slurm that honours ``--cpu-freq``.

The defaults (partition, cores and memory lines per node) are the authors' own cluster's.
A user of someone else's cluster gets none of this, and then a second property starts to
matter: copperbench emits its runs **configuration-major**, into a single array (``for config: for instance: for run`` in ``bench.py``). Slurm tends to start array elements in index
order. With the ``max_parallel_jobs`` throttle in particular, each configuration then runs in
its own stretch of time, and whatever the cluster did during that stretch is credited to
that configuration. That is the confound :ref:`invariant 1 <invariants>` exists to prevent. On
copperbench's own setup it is harmless, because isolation makes the order irrelevant.
Without isolation, the order is all the protection there is.

So the two tools answer different questions:

- **copperbench removes the noise**, if you can get the cluster set up for it, at a fixed
  cost in speed.
- **scut makes the noise non-differential.** It cannot stop neighbours from slowing a run
  down. By keeping an instance's arms together (same array, same submission, mostly the
  same node), it makes the slowdown land on every arm alike, and ``scut nodes`` measures how
  well that worked. It needs nothing from the admins and costs no throughput.

They do not exclude each other. On an isolated cluster, ``scut``'s ordering still guards what
isolation cannot: differences between nodes, and drift over the days a campaign spends in
the queue.

**What copperbench does better, and we could steal without admin rights:**

- recording per run what the node actually was;
- limits enforced on the whole process tree, not just the Slurm walltime;
- inputs staged to node-local memory before the clock starts.

Staging *outputs* there too, as it does, would cost invariant 4: a run killed before its
cleanup loses everything it wrote.

**What would make it the better choice:** being more than a user of your cluster, such as a
group-owned cluster, or admins willing to install the prolog and the resource layout.

.. _invariants:

The four things it refuses to get wrong
=======================================

Every one of these is a bug that already happened to somebody and cost a real result. They
are the reason to use this rather than a ``for`` loop and an ``sbatch`` template, and each is
pinned by a test in ``tests/test_invariants.py``:

1. **An instance's arms stay together.** Tasks are emitted instance-major, and array chunks
   are rounded to whole per-input blocks, so the arms you intend to compare share a job
   array, a submission and a node pool. Emitting program-major instead puts each arm in its
   own array at its own time on its own nodes — which confounds arm with hardware exactly.
   That silently cost one ablation its result: identical iteration counts, but one arm ran
   2.5–3× slower per iteration because it drew the later array.
2. **Two runs can never share a directory.** Run names are the input path *relative to the
   fixed prefix of its glob*, so ``testset_a/PSP7.dzn`` and ``testset_b/PSP7.dzn`` stay
   distinct. Naming by stem collapsed them, and the second silently overwrote the first's
   output. A name collision is now a hard refusal at build time, naming both files.
3. **A rerun never overwrites a previous one.** Each ``build`` allocates the next integer
   directory and repoints ``latest``. The filesystem listing is the state; there is no counter
   to drift.
4. **A killed run keeps its data.** The event file is line-buffered and flushed per event,
   and the wrapper forwards ``SIGTERM``/``SIGXCPU`` to your program rather than dying and
   leaving it orphaned — because the runs you most want to inspect are the ones that hit the
   wall clock. Relatedly, **the wrapper never outlives its program**: its read loop used to
   be able to reach a ``select()`` with both pipes already closed, which blocks in
   ``epoll_wait`` for ever. A task that hit it spent its entire allocation doing nothing,
   emitted no exit event, and ignored ``SIGTERM`` — measured at two runs in three for a
   fast command.

Notes for the curious
=====================

- **The wrapper is internal.** ``scut`` starts each task through a small stdlib-only wrapper
  that tees, parses and records. You never name it in a config. It runs under a **system**
  ``python3`` — deliberately not scut's venv and not your project's — so a batch job never has
  to have scut's environment active to run its own program. The interpreter and wrapper path
  actually used are recorded in ``tasks.json``.
- ``scut submit`` **is re-runnable.** It reads your quota (the submit limit
  that applies under Slurm's hierarchy, :doc:`slurm`) and drains as much of the
  backlog as fits, persisting after every batch. Run it again tomorrow for the rest.
- **A failed run is** ``FAILED`` **in Slurm.** When a run exits nonzero, the task's Python
  function raises, so ``sacct`` (and ``scut nodes``) shows it as ``FAILED``, not ``COMPLETED``,
  and Slurm's failure mail fires. Its exit code and output are in its run dir as before.
- ``scut submit --local`` runs the tasks right here, no scheduler: with ``--jobs`` and
  ``--at``, for real results from an idle machine of your own (see the README). A ``--jobs``
  above the physical cores it may use gets a warning: hyperthreads of one core slow each
  other down, which blurs every timing.
- **One way of running per machine.** Where Slurm is (``sbatch`` on PATH), local runs
  (``submit --local``, ``scut run``) are refused: a shared login node is no place for them.
  Where it is not, ``submit`` and ``nodes`` are refused, naming ``--local`` and ``--sacct-file``.
  To smoke-test a config, build it over a tiny glob and ``scut submit`` that. ``scut --help``
  says which kind of machine scut takes this one for, and marks what it refuses here.
- ``scut doctor`` **says what scut takes this machine for**: the host kind, the ``python3``
  the wrapper would run under, where ``wrap.py`` lives, the submit quota and the QOS it was
  read from, ``MaxArraySize``, the partitions and their node features, your associations,
  whether ``sacct`` answers. It only asks; nothing is submitted or written. On a new
  cluster, run it first, and paste its output (``--json`` for a machine) when asking for help.
- **Slurm-only, on purpose.** The ``sacctmgr`` / ``sacct`` / ``submitit`` specifics are not hidden
  behind an abstraction — a scheduler abstraction over one scheduler is a liability.
- **Legacy configs still parse.** The old ``binary`` + ``arguments`` form (where you spelled the
  wrapper invocation yourself) is read, warned about, and passed through unwrapped.
