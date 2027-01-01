==========================================
Running a script when the campaign is done
==========================================

A campaign usually ends with a script that reads every run's files and writes one table.
On a large campaign that takes hours: too long for a login node, and a chore to start
by hand once the last task has finished. Declare it in the config, and scut runs it for
you, where the tasks ran:

.. code-block:: toml

   [postprocess]
   command = ["python3", "report/collect.py", "${summary_json}", "--out", "${postprocess_dir}/results.csv"]
   time_limit_minutes = 180      # required with a command: how long it may run
   cpus = 1                      # optional, default 1
   mem_per_cpu = 4000            # optional, default: the campaign's [resource_limits]
   partition = "compute-p2"      # optional; a GPU campaign must set it (below)
   summary = true                # optional, default true; see below

The ``command`` is a token list, like a program's: nothing runs through a shell. It is run
by the ``python3`` of the machine it runs on, with nothing of scut's or the project's
environment, exactly as a task's program is. A relative path in it is relative to the
directory ``scut submit`` was run in. Four placeholders are filled in when it starts, and
only here:

``${tasks_json}``
   the campaign's ``tasks.json``: the script can read the task list, and each task's
   ``run_dir``, instead of searching the tree for run directories.

``${campaign_dir}``
   the numbered directory the campaign lives in.

``${postprocess_dir}``
   the directory of *this run* of the hook: write the output there.

``${summary_json}``
   the summary of this run (below): every task's outcome, in one file.

A GPU campaign: name a partition
================================

The job runs on the campaign's partition unless ``[postprocess] partition`` names another.
A campaign with ``[resource_limits] gpus`` must name one, even for the summary alone:
DelftBlue accepts a job without a GPU on a GPU partition and gives it none
(2026-12-30), so the job would hold part of a GPU node for nothing, which HPC staff
notice. ``scut submit`` refuses before it queues anything. Name a CPU partition:

.. code-block:: toml

   [postprocess]
   partition = "compute-p2"

If the command itself computes on a GPU, name the campaign's GPU partition again and ask
for the GPU too; the partition alone is refused:

.. code-block:: toml

   [postprocess]
   command = ["${here}/.venv/bin/python", "${here}/evaluate.py", "${summary_json}"]
   time_limit_minutes = 30
   partition = "gpu-a100"
   gpus = 1

On another partition the campaign's ``[slurm] constraint`` is not passed on. Its
``mem_per_cpu`` still is the command's default, and may be more than the partition allows
per CPU: set ``[postprocess] mem_per_cpu`` if so.

The summary
===========

Every campaign ends with a summary, whether or not it has a ``command``:
``summary.json`` in the hook's directory, with every started task's ``outcome.json``
(its exit code, signal, node and times) in one file. It is written before the command
starts, so the command can read one file instead of one per task, and so can anything that
shows a finished campaign. On a cluster filesystem that is the difference between seconds
and minutes: each file is a request to a metadata server, which answered six of them a
second on DelftBlue's ``/scratch``.

.. code-block:: json

   {
     "format": 1, "generation": 2, "written_at": "2026-11-22T18:04:11+01:00",
     "tasks": {
       "sat/arm=x/a": {"slurm_job_id": "662100_0", "outcome": {"exit_code": 0, "host": "cn12", "...": "..."}},
       "sat/arm=y/a": {"slurm_job_id": "662100_1", "outcome": null}
     }
   }

An ``outcome`` is the task's ``outcome.json``, as the wrapper wrote it; ``null`` means the
task had none when the summary was written (it was cancelled, or killed outright). Each
entry is for the Slurm job named beside it: a task run again since is in a later
generation's summary, or only in its run directory.

The summary is read one outcome at a time unless the hook is given more CPUs: ``cpus = 4``
reads four at a time (at most eight), and so does a command it runs. Its time is added to the
command's: five minutes, and a minute for every 120 tasks per CPU, which is three times what
it took on DelftBlue. Without a command, the job asks for that time, one CPU unless ``cpus``
says more, and 1000 MB.

If the summary cannot be written, the job says so in its log and runs the command all the
same. A halted or cancelled campaign gets its summary too; only the command is held back
(below).

**Turning it off.** The job takes one slot of your submit quota at the end of each campaign
(below). If that matters to you, ``summary = false`` turns it off; with no command either,
nothing runs at the end, and the campaign is as it was before the summary existed.

An example: one CSV row per task, on several CPUs
=================================================

`examples/pi-array <https://github.com/k-sidorov/scut/tree/master/examples/pi-array>`__ in
scut's repository is a campaign of 32 tasks that each estimate pi from their own seed. Its
``[postprocess]`` runs ``report.py``, which turns the runs into one table, and is meant to be
copied as the start of a report of your own:

.. code-block:: toml

   [postprocess]
   command = ["python3", "${here}/report.py",
              "${summary_json}", "${tasks_json}", "${postprocess_dir}/results.csv"]
   time_limit_minutes = 5
   cpus = 4
   mem_per_cpu = 200

It takes what scut knows about each run (exit code, node) from the summary, and reads what
the program wrote (each run's ``result.json``) in worker processes, one per CPU the job was
given. That is the part that grows with the campaign. The CSV is written by the main
process alone, row by row as the workers hand rows back in task order: rows from several
processes writing one file can interleave, so the workers compute them and one writer writes
them.

.. literalinclude:: ../examples/pi-array/report.py
   :language: python
   :start-at: def cpus_given

The job asks Slurm for the ``cpus`` it declares, and ``cpus_given`` reads back what Slurm
allotted, so the pool never has more workers than the job has CPUs. With ``cpus = 1`` (the
default) the same script runs with one worker.

When it runs
============

**On Slurm**, the hook is one more job, queued by the ``scut submit`` that leaves nothing
pending (for every campaign, since every campaign has a summary unless it says otherwise). It waits for the arrays still in the queue (``--dependency=afterany``, which lets
a job begin once the jobs it names have terminated :footcite:p:`slurm-sbatch`), so the
queue starts it and nothing of scut keeps running or polls. ``afterany``, not ``afterok``:
a campaign with failed or timed-out tasks is still one to report on. The hook takes one
slot of your submit quota, which ``scut submit`` keeps free for it; if the queue was full,
the log says so, and the next ``scut submit`` queues it. Its time limit is checked by Slurm
when it is queued, like a task's.

**Locally**, ``scut submit --local`` writes the summary and runs the command right after
the last task, in the same process. A run that stopped early (``--until``, Ctrl-C, ``--limit``) or halted has not
finished the campaign, so it does not run the hook; the run that does, does.

.. warning::

   **On a busy queue the hook can start long after the last task ended.** It is an
   ordinary job, and it is behind your other pending work: its place in the queue counts
   from the moment its tasks ended, not from when it was submitted, so jobs you queued
   earlier are older and go first. On DelftBlue (2026-12-05, ``sprio`` and
   ``scontrol show config``), a hook was still pending many hours after becoming eligible,
   getting queued behind campaigns of hundreds of tasks each. Its fair-share was the
   same as theirs; what separated them was age, and the site's backfill considered
   at most 50 jobs per user (``bf_max_job_user=50``). A small time and memory request does not help.

   So the summary of a finished campaign can lag behind it by as long as the rest of
   your queue takes. ``scut status`` shows ``generation N in flight`` meanwhile, and
   ``squeue`` shows ``Reason=Priority``. Nothing is wrong; waiting is enough. If you
   cannot wait, the tasks' own outcomes are in their run directories, and
   ``scut submit --postprocess`` queues the hook again, but at the back, with its age
   reset, so it is not quicker.

   To run the hook outside the queue, copy the campaign directory (the numbered one, with
   its ``tasks.json``) to a machine without Slurm, at any path, and run
   ``scut submit --local --postprocess`` there. scut refuses this on a Slurm machine,
   login nodes included: reading thousands of ``outcome.json`` files is not work for a
   shared node. The summary finds the runs under the copy, the wrapper recorded at build
   time (in the cluster's venv) is replaced by this scut's own, and ``tasks.json`` keeps
   the paths it was built with, so the original can still be used on the cluster. The copy
   gets its own generation number, which the cluster's ``tasks.json`` does not know. Over a
   network mount the read is slow, which is what the summary was meant to save you, so
   this suits a campaign you have copied for analysis anyway.

   **Your command has to find the runs the same way.** ``tasks.json`` records each
   ``run_dir`` as the cluster saw it. A script that opens those paths finds nothing on a
   copy (and does not fail: it reads no files). Read ``summary.json`` (``${summary_json}``),
   which has every outcome, or take each run's path relative to ``campaign_dir`` and put
   it under ``${campaign_dir}``:
   ``Path(sys.argv[3]) / Path(t["run_dir"]).relative_to(data["campaign_dir"])``.

Either way the command runs through the wrapper, as a task does: in its own process group, with
SIGTERM passed on and a grace period, and with ``stdout``, ``stderr`` and ``outcome.json``
in its directory. It is not a task: it is not in ``tasks.json``'s task list, and no count,
array or ordering of tasks knows of it.

Each run is a generation
========================

.. code-block:: text

   experiments/3/postprocess/
     1/   summary.json  out.csv  stdout  stderr  outcome.json  ...    the first run
     2/   ...                                                         a later one
     latest -> 2                                                      the newest that succeeded

A run never overwrites an earlier one: every start is a new numbered directory, and that
is what ``${postprocess_dir}`` names. ``postprocess/latest`` is a symlink to the newest
generation that **succeeded**, so whatever reads the result can use
``postprocess/latest/results.csv`` without knowing which generation made it. It is moved by
the hook that has just succeeded, atomically, and never backwards, so a run that failed or
was cancelled leaves it where it was.

New work replaces it
====================

If work is submitted after a hook was queued (a failed task rerun, ``scut build --extend``),
the hook would report on a campaign that is not finished. So the next ``scut submit`` **cancels
a hook that has not ended** (``scancel``, marked in ``tasks.json``) and queues a new one after
the new work. A hook that has already finished is left alone, with its output; the new
one becomes the next generation. A hook that was running when it was cancelled is told
SIGTERM, as any run is, and keeps what it wrote in its directory.

The hook of an extended campaign is the one the config declares *now*: it is not a task,
so changing it does not change the campaign (:doc:`chaining`).

Halted and cancelled campaigns get no command
=============================================

A halted campaign (:doc:`dependencies`) means the setup that made the results is not the
one that was declared; a campaign you cancelled is not one you want a report on. In both
cases the hook writes the summary, does not run its command, and its ``outcome.json`` says
why (``halted``, or ``skipped``).

A halt is checked by ``HALTED.json``. A cancelled campaign is recognised by what
``scancel`` leaves of it: tasks with no ``outcome.json``. When the hook starts it looks for
such tasks, and looks again for a minute and a half before it believes it, because a task that
has just ended on another node may not be visible yet on a network filesystem. The hook of a
campaign cancelled *after* every task had begun does not notice and runs.

Seeing where it is
==================

``scut status`` ends its header with the hook's state, as ``summary: ...`` when there is
no command and ``postprocess: ...`` when there is:

========================================  ============================================================
``postprocess: none``                     nothing runs at the end (``summary = false``, no command)
``waiting for the campaign to finish``    declared, and not queued: work is pending, or submit has
                                          not been run
``generation N in flight``                queued or running, no outcome yet
``generation N landed``                   succeeded; ``postprocess/latest`` points at it
``generation N failed (exit code 3)``     the command failed, or was killed (the time limit, ``scancel``)
``generation N skipped (...)``            it did not run, and the reason says why
========================================  ============================================================

It is read from the files, never from Slurm, so a hook cancelled by hand with ``scancel``
reads as in flight until the next ``scut submit``. ``scut status --json`` has the same under
``postprocess``. A command that succeeded or failed raises ``postprocess.finished`` or
``postprocess.failed`` (:doc:`user/alerts`), from the node, as the result lands; a summary
alone raises nothing, unless the job noticed something in the campaign (below).

What it notices about the campaign
==================================

The job runs when every array has ended, so it is the first moment Slurm's accounting of the
tasks is final, and it is where scut looks at what only shows once all the work is done. Today
that is one thing: a task that exited 0 although Slurm ended a step of its job
``OUT_OF_MEMORY``. When the OOM killer takes a child of the program and the program survives,
the task writes its products, scut settles it as ``done``, and nothing in its own outcome
says otherwise. Before the summary and the command, the job asks ``sacct`` about the steps of
every task that is done (``sacct -j``, one call for many tasks, asked again if it fails) and
writes ``postprocess/<n>/slurm_steps.json``:

.. code-block:: json

   {"format": 1, "generation": 1, "sacct": "ok", "arrays": ["64456331"], "checked": 18,
    "oom": [{"task_id": "...", "position": 16, "slurm_job_id": "64456331_15",
             "slurm_step_states": {"0": "OUT_OF_MEMORY", "batch": "FAILED"},
             "oom_kill_events": 37}]}

``oom_kill_events`` is read from the ``Detected N oom_kill events`` line in the task's log in
``slurmlogs/``, and is ``null`` when there is none. A ``sacct`` that could not be read says so
in ``"sacct"`` (``"unavailable: ..."``): an empty ``oom`` is then no answer, and not
"nothing found". Your command can read the file, which exists before it starts. The tasks stay
``done`` and keep their products: whether a result is still usable is for you to decide.

If there is anything in ``oom``, the hook's alert says so: ``postprocess.finished`` becomes a
warning and lists the tasks, and so does a summary-only hook, which raises nothing otherwise. A
``postprocess.failed`` keeps its severity and carries the same list. The alert is raised by
the job, after the command; if Slurm kills the job outright (the command ignores its SIGTERM
past ``KillWait``, a node fails) there is no alert, as there is none of the hook's own, but the
file is already written. ``scut status`` reads the file, and shows ``done 16 (2 oom)``
(:doc:`campaign`). Which step states Slurm gives after an OOM kill is documented only in
part :footcite:p:`slurm-sacct`; the rehearsal ``oom-child`` measures it on a cluster.

If it failed
============

Read its ``stderr`` in the generation's directory, fix the script, and run it again:

.. code-block:: bash

   scut submit --postprocess            # Slurm: queues it again, once nothing is pending
   scut submit --local --postprocess    # here

This is a new generation; ``latest`` is unchanged until it succeeds.

.. rubric:: Sources

.. footbibliography::
