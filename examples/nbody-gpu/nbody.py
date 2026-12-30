"""One task of the campaign: a star cluster collapsing under its own gravity.

    python nbody.py <seed> <q> [--bodies N] [--steps K] [--device gpu|cpu]

`bodies` stars of equal mass fill a sphere of radius 1 (G = total mass = 1).
The seed places them and picks their velocities' directions; `q` is the
initial virial ratio, kinetic over |potential| energy: 0.5 is a cluster in
balance, 0 one that starts at rest and falls in on itself.  A cold collapse
throws some stars out for good, and how many is what the campaign measures.

Every star pulls on every other, so a step costs bodies**2 interactions
(268 million for 16384 stars): one small kernel over large arrays, which is
what a GPU is good at.  The code is the same on both devices, since CuPy has
NumPy's interface; `--device cpu` is there to compare them.  It never falls
back on its own: a task that asked for a GPU and has none must fail, not
quietly take a hundred times as long.

Writes result.json into its run dir ($EXPERIMENT_RUN_DIR), the declared
product.
"""

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

import numpy as np

#: Plummer softening: keeps the force between two very close stars finite.
EPS = 0.05
DT = 0.005
#: Rows of the pair matrix held at once; 2048 x 16384 float32 is 128 MiB.
BLOCK = 2048


def pair_blocks(xp, pos):
    """(rows, 1 / softened distance) for each block of rows of the pair matrix."""
    sq = (pos * pos).sum(axis=1)
    for lo in range(0, len(pos), BLOCK):
        rows = slice(lo, lo + BLOCK)
        # |a - b|^2 = |a|^2 + |b|^2 - 2 a.b, so that the work is a matrix
        # product, the thing GPUs (and BLAS on a CPU) do fastest.
        r2 = sq[rows, None] + sq[None, :] - 2 * (pos[rows] @ pos.T) + EPS**2
        yield rows, 1 / xp.sqrt(r2)


def accelerations(xp, pos, mass):
    acc = xp.empty_like(pos)
    for rows, inv in pair_blocks(xp, pos):
        w = mass * inv * inv * inv
        acc[rows] = w @ pos - pos[rows] * w.sum(axis=1)[:, None]
    return acc


def potentials(xp, pos, mass):
    """Each star's potential energy per unit mass, without its own term."""
    phi = xp.empty(len(pos), dtype=xp.float64)
    for rows, inv in pair_blocks(xp, pos):
        phi[rows] = -mass * (inv.sum(axis=1, dtype=xp.float64) - 1 / EPS)
    return phi


def energies(xp, pos, vel, mass):
    """(each star's total energy per unit mass, the cluster's total energy)."""
    kinetic = 0.5 * (vel * vel).sum(axis=1, dtype=xp.float64)
    phi = potentials(xp, pos, mass)
    # Each pair appears in two stars' potentials, hence the half.
    total = float(mass * (kinetic.sum() + 0.5 * phi.sum()))
    return kinetic + phi, total


def initial_state(seed, bodies):
    """Positions and velocities, drawn with NumPy whatever the device, so that
    a seed means the same cluster on both."""
    rng = np.random.default_rng(seed)
    direction = rng.normal(size=(bodies, 3))
    direction /= np.linalg.norm(direction, axis=1)[:, None]
    pos = direction * rng.random(bodies)[:, None] ** (1 / 3)
    vel = rng.normal(size=(bodies, 3))
    vel -= vel.mean(axis=0)
    return pos.astype(np.float32), vel.astype(np.float32)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("seed", type=int)
    ap.add_argument("q", type=float)
    ap.add_argument("--bodies", type=int, default=16384)
    ap.add_argument("--steps", type=int, default=1000)
    ap.add_argument("--device", choices=["gpu", "cpu"], default="gpu")
    # scut appends the input's arguments; this campaign's input is a stand-in.
    ap.add_argument("ignored", nargs="*", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.device == "gpu":
        import cupy as xp  # only here, so that --device cpu needs NumPy alone

        name = xp.cuda.runtime.getDeviceProperties(0)["name"].decode()
    else:
        xp, name = np, "cpu"
    print(f"seed {args.seed}, q {args.q}, {args.bodies} bodies on {name}", flush=True)

    mass = 1 / args.bodies
    pos, vel = (xp.asarray(a) for a in initial_state(args.seed, args.bodies))
    # Scale the random velocities so that the virial ratio is exactly q.
    potential = 0.5 * mass * float(potentials(xp, pos, mass).sum())
    kinetic = 0.5 * mass * float((vel * vel).sum(dtype=xp.float64))
    vel *= (args.q * abs(potential) / kinetic) ** 0.5
    _, start_energy = energies(xp, pos, vel, mass)

    start = time.perf_counter()
    acc = accelerations(xp, pos, mass)
    for step in range(1, args.steps + 1):
        # Leapfrog (kick, drift, kick): energy errors stay bounded.
        vel += 0.5 * DT * acc
        pos += DT * vel
        acc = accelerations(xp, pos, mass)
        vel += 0.5 * DT * acc
        if step % 100 == 0:
            print(f"step {step}/{args.steps}", flush=True)

    # Measured from the centre of the stars still bound: the escapers would
    # otherwise drag it along.
    per_star, end_energy = energies(xp, pos, vel, mass)
    bound = per_star < 0
    radius = xp.linalg.norm(pos - pos[bound].mean(axis=0), axis=1)
    result = {
        "seed": args.seed,
        "q": args.q,
        "bodies": args.bodies,
        "steps": args.steps,
        "escaped_fraction": 1 - float(bound.mean()),
        "half_mass_radius": float(xp.median(radius)),
        # How far total energy moved: the check that DT was small enough.
        "energy_drift": abs(end_energy - start_energy) / abs(start_energy),
        "seconds": round(time.perf_counter() - start, 3),
        "device": name,
        "host": socket.gethostname(),
    }
    print(json.dumps(result), flush=True)
    run_dir = Path(os.environ.get("EXPERIMENT_RUN_DIR", "."))
    (run_dir / "result.json").write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
