# nbody-gpu: a campaign that wants a GPU

How many stars does a collapsing star cluster throw out, and how does that
depend on how much the stars were moving at the start? Each of 32 tasks draws
a cluster of 16384 stars from its seed, gives it an initial virial ratio `q`
(0.5 is in balance, near 0 is almost at rest), and follows it for 1000 steps
under its own gravity. Once the last task has ended, `report.py`, the
`[postprocess]` command, averages the escaped fraction over the seeds of each
`q`.

Every star pulls on every other, so a step is 268 million interactions on a
few large arrays: the kind of work a GPU is for. `nbody.py` uses CuPy, which
has NumPy's interface, so `--device cpu` runs the same code without one. A
task took about 2.5 minutes on a GeForce GTX 1660 (2026-12-30); at the speed
of a five-step trial on one CPU core of the same machine it would take over
half an hour.

## The environment

Made once, where there is a network (on a cluster, the login node). It takes
about 3 GB, since the CUDA libraries come with it; only the driver has to be
on the machine that computes.

```bash
cd nbody-gpu
uv venv .venv
uv pip install numpy "cupy-cuda12x[ctk]"
```

CUDA 12, not 13: CUDA 13 no longer supports the V100.

## Try one task

```bash
.venv/bin/python nbody.py 1 0.05                          # on the GPU
.venv/bin/python nbody.py 1 0.05 --steps 5 --device cpu   # compare the time
```

The first run takes some seconds longer while CuPy compiles its kernels (it
keeps them in `~/.cupy`).

## On a cluster (DelftBlue)

On the login node, with the 2026 stack loaded: the 2025 Python crashes on the V100
nodes, and a later `module load` can swap it back in, so look first.

```bash
module load 2026 cpu python
python3 --version                 # 3.13
cd nbody-gpu                      # make the environment here, as above

scut build sweep.toml -Dhere=$PWD -Dpartition=gpu-v100 -Dcpu_partition=compute-p2 \
    -Daccount=research-<faculty>-<department>
scut plan                         # 32 tasks; the `wrapper` line should name the 2026 Python
scut submit --limit 1             # one task first
```

When `scut status` shows it `done`, look at its `stdout` (`seed ... on Tesla V100S...`),
then submit the rest:

```bash
scut submit
```

At most 8 tasks run at once. Once the last has ended, a job on `compute-p2` writes
`experiments/latest/postprocess/latest/escapers.csv`. For A100s, give
`-Dpartition=gpu-a100`.

## On your own GPU

One task at a time, since two would share the GPU:

```bash
scut build sweep.toml -Dhere=$PWD -Dpartition=none -Dcpu_partition=none -Daccount=none
scut submit --local
cat experiments/latest/postprocess/latest/escapers.csv
```

The 32 tasks took about 2.5 minutes each on a GeForce GTX 1660.

A row's `worst_energy_drift` says whether to believe it: the total energy of an
isolated cluster does not change, so what did is the integrator's error.
