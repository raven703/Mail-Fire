#!/usr/bin/env python3
"""Explicit connected-host preparation only. No download in runtime."""
import hashlib
import json
from pathlib import Path
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
lock = json.loads((ROOT / "semantic/visual.lock.json").read_text())
target = ROOT / "semantic/visual-model/model.onnx"
target.parent.mkdir(parents=True, exist_ok=True)

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

if target.exists() and digest(target) == lock["sha256"]:
    print("Visual graph already verified")
else:
    url = f"https://huggingface.co/{lock['repository']}/resolve/{lock['revision']}/{lock['file']}"
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            with urlopen(url, timeout=60) as response:
                total = 0
                while chunk := response.read(1024*1024):
                    total += len(chunk)
                    if total > 120*1024**2:
                        raise ValueError("Visual graph size limit")
                    f.write(chunk)
            f.flush()
            if digest(temp) != lock["sha256"]:
                raise ValueError("Visual graph SHA-256 mismatch")
            temp.chmod(0o644)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    print("Visual graph verified:", target)
