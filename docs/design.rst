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
stopped being maintained (its last commit is from June 2025). What scut kept
from gourd is the central idea: the runs are declared in a TOML file, and the
tool expands and tracks them. It goes well beyond that:

- **Variables.** Everything that differs between machines is a
  ``${variable}`` supplied at build time, so one committed config builds on
  any cluster, and the campaign records each value and where it came from
  (:doc:`variables`).
- **Factors.** Named factors whose levels multiply into the task set, so a
  comparison is declared once rather than spelled out per program.
- **Dependencies.** The code and binaries a campaign runs are fingerprinted
  at build and checked before anything runs, and again by every run; a
  change halts the campaign instead of mixing two versions in one result.
- **The cluster's own rules.** Quota read from Slurm's limit hierarchy,
  arrays cut to whole per-input blocks, the hardware each run landed on
  (:doc:`slurm`).

And the parts that matter have tests.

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
     - keeping the arms of a comparison on one node, by construction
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

`Row <https://row.readthedocs.io/>`__ :footcite:p:`row` is the obvious question to ask here. It is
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

**Where Row is stronger: blocking is declarative.** ``sort_by`` +
``split_by_sort_key`` puts all of an instance's arms into one group, so one
job, on one node. The arms of a comparison then share their hardware exactly,
by construction, which is the property :ref:`invariant 1 <invariants>` is
about. scut only approximates it: an instance's arms are adjacent elements of
one array, so they usually land on the same node (about 81 % did in the
campaign that measured it), and ``scut nodes`` reports the rest.

scut cannot take Row's answer, because packing the arms into one job runs
them one after another in the same allocation, and then the order of the arms
becomes part of the measurement:

- **Warm state favours the later arms.** The first arm reads the instance,
  the program binary and its libraries from the shared filesystem; the arms
  after it find them in the node's page cache. On ``/scratch``, whose latency
  depends on everyone else's load, that difference can exceed the effect
  being measured, and it always points the same way.
- **The arms share one wall-clock budget.** An arm that runs to its time
  limit leaves less for the ones after it, and when Slurm kills the job at
  its limit, every arm not yet finished is lost with it, not just the one that
  overran (:ref:`invariant 4 <invariants>` keeps a killed run's data, not the
  data of runs that never started).
- **A long job backfills worse.** Five arms of five minutes are one
  25-minute job instead of five five-minute array elements, and the short
  shape is what a contended cluster schedules soonest.

Running the arms side by side in one job instead would avoid the order, but
they would then compete for the node's memory bandwidth and caches, and an
allocation of several CPUs queues longer than single-CPU array elements.
scut keeps one run per array element, and measures how well co-location
worked instead of forcing it.

**Completion** works differently, too. Row derives it from products: a
directory is done when its declared products exist, and everything else is
eligible again on the next submit. scut records it: every run's wrapper writes
an ``outcome.json`` that settles the task (``done`` or ``failed``, with
``produced`` checked against the declared products), and a run stopped because
a dependency changed is halted and goes back to ``pending``. One case is not
settled yet: a run whose wrapper was itself SIGKILLed, or lost to a node
failure, writes nothing and stays ``submitted``. Its design is `#16
<https://github.com/k-sidorov/scut/issues/16>`__: a recorded ``lost`` status
from Slurm's accounting, and ``scut requeue``.

Why not copperbench?
--------------------

`copperbench <https://github.com/tlyphed/copperbench>`__ comes from :footcite:t:`fichte2024parallel`.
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

**What copperbench measures more cleanly**, apart from isolation:

- **Limits on the program, not the job.** ``runsolver`` limits the CPU time
  and memory of the whole process tree a run starts: the solver, and any
  helper it forks. So every run gets the same CPU budget however busy the
  node is, and the same run always stops at the same point. scut's limit is
  Slurm's ``time_limit_minutes``, which is wall-clock time for the whole array
  element. On a busy node a run gets less CPU in the same wall-clock time, and
  a run that overruns is killed by Slurm (with SIGTERM and a grace period,
  which invariant 4 relies on). Whether a time-out is a property of the solver
  or of the neighbours then depends on the node. A CPU-time limit that is the
  same on every node is up to the program (most solvers take one), and
  ``scut nodes`` shows on which nodes the time-outs happened. Enforcing one
  in the wrapper would need it to watch the process tree, which it does not
  do today.
- **Inputs staged before the clock starts.** copperbench copies each run's
  input files to ``/dev/shm``, memory on the node, and only then starts the
  timed run, so the run never reads its input from the shared filesystem
  while being timed. scut runs the program on its inputs where they are,
  usually on ``/scratch``, whose latency depends on everyone else's I/O, and
  the program's time includes that read. For a small instance this is noise;
  for a large one it can be a real part of the time, and it differs between
  nodes and hours. Staging would need nothing from the admins, but scut would
  have to know which arguments are input files to copy.

Staging *outputs* there too, as copperbench does, would cost invariant 4: a
run killed before its cleanup loses everything it wrote.

Recording the node per run is not on this list: scut has it too. ``scut
nodes`` reads from ``sacct`` which node each run was on, and from ``sinfo``
that node's CPU features.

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
3. **The filesystem is the database, one file per fact.** Each ``build`` allocates the
   next integer directory and repoints ``latest``, so a rerun never overwrites a previous
   one, and the listing is the state: there is no counter to drift. The same rule holds throughout. Each run settles itself in its own
   ``outcome.json``, an alert is one file published by a hard link that cannot replace an
   existing one, a finished task takes a numbered ticket by an exclusive create, a halt is
   one ``HALTED.json``, and ``tasks.json`` is only ever replaced whole, by rename, by the one
   command holding its lock; the runs never write it.

   The reason is where scut runs. On a university cluster, the files the login and compute
   nodes share live on NFS. There, an exclusive create (on NFSv3 and later), a hard link
   and a rename that replaces a file are atomic :footcite:p:`man-open,man-rename`, but appends
   from more than one process "may lead to corrupted files" :footcite:p:`man-open`, and file
   locks are emulated over the network, with behaviour that depends on the mount
   :footcite:p:`man-flock`. An embedded database such as SQLite relies on exactly those
   locks: its documentation warns that buggy locking, "especially [on] network
   filesystems and NFS in particular", can corrupt a database
   :footcite:p:`sqlite-corrupt,sqlite-whentouse`, and its WAL mode "does not work over a
   network filesystem" because every process must be on one host :footcite:p:`sqlite-wal`.
   And it keeps everything in one file. An NFS hiccup that corrupts a file is then lethal to the whole campaign.
   With one file per fact, it costs one run's record, and the rest of the campaign
   survives it. The test pins the most visible case: a rerun never overwrites a previous
   one.
4. **A killed run keeps its data.** The wrapper hands each line of your program's output
   on as soon as it arrives, the run dir's ``stdout``, ``stderr`` and event file are
   flushed per line, and the wrapper forwards ``SIGTERM``/``SIGXCPU`` to your program
   rather than dying and leaving it orphaned — because the runs you most want to inspect are the ones that hit the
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
  ``--at``, for real results from an idle machine of your own (:doc:`local`). A ``--jobs``
  above the physical cores it may use gets a warning: hyperthreads of one core slow each
  other down, which blurs every timing.
- **One way of running per machine.** Where Slurm is (``sbatch`` on PATH), local runs
  (``submit --local``, ``scut run``) are refused: a shared login node is no place for them.
  Where it is not, ``submit`` and ``nodes`` are refused, naming ``--local`` and ``--sacct-file``.
  To smoke-test a config, build it over a tiny glob and ``scut submit`` that. ``scut --help``
  says which kind of machine scut takes this one for, and marks what it refuses here.
- ``scut doctor`` **says what scut takes this machine for**: the host kind, the ``python3``
  the wrapper would run under, where ``wrap.py`` lives, the submit quota and the QOS it was
  read from, ``MaxArraySize``, what Slurm does at the time limit (``KillWait`` and the
  like), the partitions and their node features, your associations, whether ``sacct``
  answers. It only asks; nothing is submitted or written. The report opens with what to do
  (every finding's remedy in one list, alone with ``--todo``), then the findings grouped by
  verdict, warnings first, so the part to act on is never below a screen of facts. On a new
  cluster, run it first, and paste its output (``--json`` for a machine) when asking for help.
- **Slurm-only, on purpose.** The ``sacctmgr`` / ``sacct`` / ``submitit`` specifics are not hidden
  behind an abstraction — a scheduler abstraction over one scheduler is a liability.

.. rubric:: Sources

.. footbibliography::
