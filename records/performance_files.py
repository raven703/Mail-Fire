"""Private file exchange on the existing persistent, web-only /tmp volume."""
import json
import os
import tempfile
from pathlib import Path

DIRECTORY = Path("/tmp/mice-performance")
MAX_BYTES = 16384


def read(name):
    path = DIRECTORY / name
    if DIRECTORY.is_symlink() or path.is_symlink():
        raise OSError("Unsafe performance file")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_BYTES:
        raise ValueError("Performance file too large")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Invalid performance file")
    return result


def write(name, value):
    if name not in ("performance.json", "status.json"):
        raise ValueError("Invalid performance file name")
    DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    if DIRECTORY.is_symlink() or DIRECTORY.stat().st_uid != os.getuid() or DIRECTORY.stat().st_mode & 0o077:
        raise OSError("Unsafe performance directory")
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if len(raw) > MAX_BYTES:
        raise ValueError("Performance file too large")
    fd, filename = tempfile.mkstemp(prefix=".performance-", dir=str(DIRECTORY))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, DIRECTORY / name)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)
