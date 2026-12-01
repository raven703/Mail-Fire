"""Fetch the official Surya 2.5 GGUF release, validating pinned sizes and hashes."""
import argparse
import hashlib
import json
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--output", type=Path, default=root / "surya/models")
models = parser.parse_args().output.resolve()
lock = json.loads((root / 'surya/models.lock.json').read_text())
checksums = []
for name, expected in lock["files"].items():
    target = models / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temporary = target.with_suffix(target.suffix + '.part')
        urllib.request.urlretrieve(
            f'https://huggingface.co/{lock["repository"]}/resolve/{lock["revision"]}/{name}', temporary)
    else:
        temporary = target
    if temporary.stat().st_size != expected["bytes"]:
        raise RuntimeError('Surya size mismatch: ' + name)
    with temporary.open('rb') as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        if digest.hexdigest() != expected["sha256"]:
            raise RuntimeError('Surya checksum mismatch: ' + name)
    if temporary != target:
        temporary.replace(target)
    checksums.append(f'{expected["sha256"]}  {name}\n')
(models / "SHA256SUMS").write_text("".join(checksums))
print('Surya model checksums verified')
