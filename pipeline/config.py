"""Per-group process/resource settings. No heavy application imports."""

import os

TECHNICAL_RETENTION_KIND = "maintenance.technical_retention"
TECHNICAL_RETENTION_SCHEDULE = "9f644100-0000-4000-8000-000000000004"

GROUPS = (
    "neural",
    "neural_training",
    "semantic",
    "ingestion",
    "analysis",
    "extraction",
    "ocr",
    "ocr_deep",
    "detection",
    "ml",
    "llm",
    "policy",
    "notifications",
    "training",
    "maintenance",
)


ONNX_JOBS = {"models.onnx_export", "models.horizon_onnx_validate"}


def limits(group, kind=None):
    if group not in GROUPS:
        raise ValueError(f"Unknown worker group: {group}")
    prefix = "MICE_" + group.upper() + "_"
    default_timeout = "7200" if group in {"training", "neural_training"} else "720" if group == "analysis" else "300"
    hard = int(os.environ.get(prefix + "TIMEOUT", default_timeout))
    soft = int(os.environ.get(prefix + "SOFT_TIMEOUT", str(max(1, hard - 15))))
    # Explicit admin validation is not a mail inference task. Keep the
    # publisher and durable ownership deadline in agreement.
    if group == "neural" and kind in ONNX_JOBS:
        hard, soft = 7200, 7185
    concurrency = int(os.environ.get(prefix + "CONCURRENCY", "1"))
    prefetch = int(os.environ.get(prefix + "PREFETCH", "1"))
    if min(hard, soft, concurrency, prefetch) < 1 or soft >= hard:
        raise ValueError(f"Invalid worker limits for {group}")
    return {
        "hard": hard,
        "soft": soft,
        "concurrency": concurrency,
        "prefetch": prefetch,
        "max_memory_kb": int(os.environ.get(prefix + "MAX_MEMORY_KB", "0")),
        "max_tasks": int(os.environ.get(prefix + "MAX_TASKS", "0")),
    }
