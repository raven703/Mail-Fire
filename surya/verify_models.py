"""Verify embedded Surya weights against the reviewed source lock."""
import hashlib
import json
from pathlib import Path


def verify(root=Path("/opt/surya-models")):
    lock = json.loads((root / "models.lock.json").read_text())
    for name, expected in lock["files"].items():
        path = root / name
        if path.stat().st_size != expected["bytes"]:
            raise RuntimeError("Surya model size mismatch: " + name)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected["sha256"]:
            raise RuntimeError("Surya model checksum mismatch: " + name)
    print("Surya model integrity verified")


if __name__ == "__main__":
    verify()