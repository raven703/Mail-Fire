#!/usr/bin/env python3
"""Materialize the pinned MIT RuT5 checkpoint on the connected build host only."""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / "neural/rut5.lock.json").read_text())
TARGET = ROOT / "neural/rut5-model"


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            result.update(block)
    return result.hexdigest()


def prepare():
    with tempfile.TemporaryDirectory(dir=TARGET.parent, prefix=".rut5-") as directory:
        stage = Path(directory)
        hashes = {}
        for name in LOCK["files"]:
            url = f'https://huggingface.co/{LOCK["repository"]}/resolve/{LOCK["revision"]}/{name}'
            path = stage / name
            limit = 300 * 1024 * 1024 if name == "model.safetensors" else 2 * 1024 * 1024
            if TARGET.is_dir() and (TARGET / name).is_file() and (TARGET / "manifest.json").is_file():
                previous = json.loads((TARGET / "manifest.json").read_text())
                if (previous.get("revision") == LOCK["revision"] and
                        previous.get("files", {}).get(name) == digest(TARGET / name)):
                    shutil.copyfile(TARGET / name, path)
            if not path.exists():
                with urlopen(url, timeout=60) as response, path.open("wb") as stream:
                    size = 0
                    while block := response.read(1024 * 1024):
                        size += len(block)
                        if size > limit:
                            raise ValueError(f"Oversized RuT5 file: {name}")
                        stream.write(block)
            hashes[name] = digest(path)
        if hashes["model.safetensors"] != LOCK["weights_sha256"]:
            raise ValueError("Pinned RuT5 weights SHA-256 mismatch")
        (stage / "manifest.json").write_text(json.dumps({
            "repository": LOCK["repository"], "revision": LOCK["revision"],
            "files": hashes, "license": LOCK["license"],
        }, indent=2) + "\n")
        TARGET.mkdir(exist_ok=True)
        for path in stage.iterdir():
            path.replace(TARGET / path.name)
    print(f"RuT5 verified: {TARGET}")


if __name__ == "__main__":
    prepare()
