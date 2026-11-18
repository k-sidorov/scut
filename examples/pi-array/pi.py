"""One task of the array: a Monte Carlo estimate of pi from its own seed.

Throws `samples` random points into the unit square and counts the hits
inside the quarter circle; 4 * hits / samples estimates pi.  Each task is
independent (its own seed), and the campaign's estimate is the pooled one,
whose error shrinks as 1/sqrt(total samples): the job-array version of
Slurm's "compute pi" hello world.

Writes result.json into its run dir ($EXPERIMENT_RUN_DIR), the declared
product.  Stdlib only, Python 3.9+, as on a compute node.
"""

import json
import os
import random
import socket
import sys
import time
from pathlib import Path


def main() -> int:
    seed, samples = int(sys.argv[1]), int(sys.argv[2])
    rng = random.Random(seed)  # noqa: S311 -- a simulation, not a secret
    start = time.perf_counter()
    hits = 0
    for _ in range(samples):
        x, y = rng.random(), rng.random()
        hits += x * x + y * y <= 1.0
    seconds = time.perf_counter() - start
    result = {
        "seed": seed,
        "samples": samples,
        "hits": hits,
        "pi": 4 * hits / samples,
        "host": socket.gethostname(),
        "seconds": round(seconds, 3),
    }
    print(json.dumps(result), flush=True)
    run_dir = Path(os.environ["EXPERIMENT_RUN_DIR"])
    (run_dir / "result.json").write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
