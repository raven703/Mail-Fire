"""Apply explicit PyTorch thread budgets before the first neural task."""
import logging
import os
from functools import lru_cache


@lru_cache(maxsize=1)
def configure():
    # Keep ordinary test/CLI and legacy worker imports dependency-free.
    if os.environ.get("MICE_WORKER_GROUP") != "neural":
        return
    import torch

    intra = int(os.environ.get("MICE_NEURAL_THREADS", "0"))
    inter = int(os.environ.get("MICE_NEURAL_INTEROP_THREADS", "0"))
    if not 0 <= intra <= 32 or not 0 <= inter <= 32:
        raise ValueError("Invalid neural thread budget")
    if intra:
        torch.set_num_threads(intra)
    if inter:
        torch.set_num_interop_threads(inter)
    logging.getLogger(__name__).info("Neural worker threads intra=%d inter=%d",
        torch.get_num_threads(), torch.get_num_interop_threads())
