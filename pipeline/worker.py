"""One independently scalable worker group per process/container."""

import os
import sys

# Set native thread budgets before importing Celery/Django/model libraries.
# Zero means retain the runtime's current defaults.
if os.environ.get("MICE_WORKER_GROUP") == "neural":
    threads = int(os.environ.get("MICE_NEURAL_THREADS", "0"))
    if not 0 <= threads <= 32:
        raise ValueError("Invalid neural thread budget")
    if threads:
        for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            os.environ[key] = str(threads)

from mice.celery import app  # noqa: E402
from pipeline.config import limits  # noqa: E402


def main():
    group = os.environ["MICE_WORKER_GROUP"]
    bound = limits(group)
    args = [
        "worker",
        "--loglevel=INFO",
        "--pool=prefork",
        "--queues=" + group,
        "--hostname=" + group + "@%h",
        "--concurrency=" + str(bound["concurrency"]),
        "--prefetch-multiplier=" + str(bound["prefetch"]),
        "--soft-time-limit=" + str(bound["soft"]),
        "--time-limit=" + str(bound["hard"]),
    ]
    if bound["max_memory_kb"]:
        args.append("--max-memory-per-child=" + str(bound["max_memory_kb"]))
    if bound["max_tasks"]:
        args.append("--max-tasks-per-child=" + str(bound["max_tasks"]))
    app.worker_main(args + sys.argv[1:])


if __name__ == "__main__":
    main()
