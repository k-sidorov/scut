====================
What ends up on disk
====================

One numbered directory per campaign, and everything about it inside. The
filesystem is scut's database (:ref:`invariant 3 <invariants>`), so ``ls``
shows the state:

.. code-block:: text

   experiments/
     latest -> 3
     3/
       tasks.json                     the whole campaign: every command, factor, status, job id
       running.json                   while a local run goes: which tasks are in flight
       HALTED.json                    only while halted: which dependency changed, where, when
       halts/<time>.json              earlier halts, archived when the campaign resumed
       MUTED.json                     only while muted: push no alerts about it (`scut alerts mute`)
       finished/                      on Slurm: tickets that tell which task finished last
       unrecorded/<job>.json          only if tasks.json could not be written after sbatch
       slurmlogs/
       schedules/<id>.log, <id>.json  local timed runs: their log and outcome (:doc:`local`)
       nodes.tsv                      from `scut nodes`: each task's node, state, elapsed, features
       experiments/run/seed=1+solver=cbc/instances/setA/p1/
           stdout  stderr  argv.json  events/events-<ts>.jsonl  outcome.json
           env.txt                    only with output_envs = true

Beside the config, ``.scut/variables.toml`` holds the values typed at a prompt
(:doc:`config`). What scut keeps in your home directory (alert settings, the
alert store, the campaign registry) is on :doc:`user/index`.

``outcome.json`` is each run's sentinel. The wrapper deletes it (and the declared products)
when the run starts, and writes it last and atomically once the run has exited: exit code,
forwarded signal, the host, each product's size and sha256, ``produced``, and the dependency hashes the
run was checked against (or ``halted``, or ``dependency_changed``). A file left behind by a
killed run therefore never counts, so a program needs no write-to-temp-then-rename of its
own. On Slurm, ``scut submit`` reads these back and moves finished tasks out of ``submitted``.
It also has four times, as integer microseconds since the Unix epoch: ``started_at_us`` (the
wrapper started), ``program_started_at_us``, ``program_exited_at_us`` and ``finished_at_us`` (the
outcome was written).
The program's own time is the middle span; the outer two are the wrapper's, mostly hashing
the dependencies before and after the run, and Slurm's elapsed time counts them too.

``scut nodes`` adds each node's features (CPU vendor and model, on sites that label nodes)
from one ``sinfo`` call, and warns when the campaign ran on more than one kind. It asks
``sinfo`` only when it asked ``sacct``: a saved sacct (``--sacct-file``) may be another
cluster's, so its features come from ``--sinfo-file``, a saved ``sinfo -N -h -o '%N|%P|%l|%f'``
(the listing ``scut doctor`` reads for its partitions).

A numbered campaign dir can be copied to another machine and read there: ``status``,
``collect`` and ``nodes --sacct-file`` find the run dirs under wherever ``tasks.json`` now is
(for campaigns built since ``tasks.json`` records ``campaign_dir``).

A run's ``stdout``, ``stderr`` and events file are written out line by line, as the
program writes them, so a run killed with no chance to clean up (out of memory, or
``SIGKILL`` at the end of Slurm's grace period) still has every line it printed. Its
``outcome.json`` is missing, which is how you tell such a run apart.

Run directories are named by their factors and their input path, so you can find a cell by
``ls`` and a ``grep``, without decoding a positional index.
