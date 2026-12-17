#!/usr/bin/env python3
"""Explicit connected-host download; never called by runtime or offline builds."""
import argparse
import hashlib
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.russian_docs_assets import ASSETS, BASE_URL


def prepare(root):
    for name, (release, asset, size, sha) in ASSETS.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size == size and hashlib.sha256(target.read_bytes()).hexdigest() == sha:
            continue
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                h = hashlib.sha256()
                total = 0
                with urlopen(BASE_URL + release + "/" + asset, timeout=60) as response:
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > size:
                            raise ValueError("RussianDocsOCR download exceeds locked size")
                        h.update(chunk)
                        stream.write(chunk)
                stream.flush()
                if total != size or h.hexdigest() != sha:
                    raise ValueError("RussianDocsOCR download checksum mismatch")
                temp.chmod(0o644)
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
    for name in ('RussianDocsOCR-MIT.txt', 'RussianDocsOCR-NOTICE.txt'):
        (root / name).write_bytes((ROOT / 'docs/licenses' / name).read_bytes())
    print("RussianDocsOCR artifacts verified:", root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "semantic/russian-docs-model")
    prepare(parser.parse_args().output)
