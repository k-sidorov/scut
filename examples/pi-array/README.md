# pi-array: run on the cluster, analyse on your laptop

The job-array version of Slurm's "compute pi": 32 tasks each estimate pi by
Monte Carlo from their own seed (2 million points, a few seconds each), and
your laptop pools them into one estimate. It shows that a campaign copied off
the cluster can still be read and analysed elsewhere, and how a `[postprocess]`
script (`report.py`) can make a table of the runs on several CPUs, on the
cluster, as soon as the campaign has finished.

## On the cluster

Copy this directory there, then:

```bash
cd pi-array
scut build sweep.toml -Dhere=$PWD -Dpartition=<partition> -Daccount=<account>
scut submit
```

Once the last task has ended, one more job runs `report.py`, the campaign's
`[postprocess]` command: on 4 CPUs, it writes one row per task to
`experiments/latest/postprocess/latest/results.csv` and prints the pooled
estimate in that directory's `stdout`. `scut status` says when it has landed.
It is a template for a report of your own: see the docstring, and "Running a
script when the campaign is done" in scut's documentation (`docs/postprocess.rst`).

Once `scut status` shows nothing pending or submitted:

```bash
scut nodes                                   # which node ran each task -> nodes.tsv
tar czf ~/pi-array.tgz -C experiments "$(readlink experiments/latest)"
```

## On your laptop

scut runs on Linux only (macOS is planned, #38): on a Mac, use WSL2's or a
Linux machine's shell, or try it on the cluster itself by unpacking the
archive into another directory there. In this directory:

```bash
scp <cluster>:pi-array.tgz . && tar xzf pi-array.tgz      # -> 1/
scut status 1/tasks.json
scut collect 1/tasks.json --into corpus/
python3 analyze.py 1 corpus
```

`collect` should say `32 collected`, and `analyze.py` prints the pooled
estimate, something like `pi ~ 3.1416 +- 0.0002`, the nodes it ran on, and
`OK: the campaign is readable here`. Otherwise it says what is missing.
