"""Shared artifact limits; database binary values must stay below 1 GiB."""
import os

MIB = 1024 * 1024
# Leave headroom for PostgreSQL bytea, driver and serialization overhead.
MAX_SUPPORTED_MIB = 896
DEFAULT_MIB = 768


def artifact_limit():
    value = int(os.environ.get("MICE_MAX_MODEL_SIZE_MIB", str(DEFAULT_MIB)))
    if not 1 <= value <= MAX_SUPPORTED_MIB:
        raise ValueError(f"MICE_MAX_MODEL_SIZE_MIB must be 1..{MAX_SUPPORTED_MIB}")
    return value * MIB


MAX_ARTIFACT = artifact_limit()
