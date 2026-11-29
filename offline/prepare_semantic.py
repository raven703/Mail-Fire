"""Explicit ONE-TIME network preparation. No model imports, sessions or inference.

Run with --allow-download; normal build.sh never calls this network preparer.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from build_bundle import ROOT, sha

REPO = "Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


def prepare(source, cache, pip):
    cache.mkdir(parents=True, exist_ok=True)
    lock = source / "requirements.semantic.lock"
    wheels = cache / "wheels"
    wheels.mkdir(exist_ok=True)
    subprocess.run([pip, "download", "--only-binary=:all:", "--platform", "manylinux2014_x86_64",
                    "--platform", "manylinux_2_28_x86_64", "--python-version", "3.12", "--implementation", "cp",
                    "--abi", "cp312", "--dest", str(wheels), "-r", str(lock)], check=True)
    info = json.load(urllib.request.urlopen("https://huggingface.co/api/models/" + REPO))
    revision = info["sha"]
    tree = json.load(urllib.request.urlopen(f"https://huggingface.co/api/models/{REPO}/tree/{revision}"))
    entries = {item["path"]: item for item in tree if item["type"] == "file"}
    names = ("config.json", "model_optimized.onnx", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")
    folder = "models--" + REPO.replace("/", "--")
    snapshot = cache / "models" / folder / "snapshots" / revision
    snapshot.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in names:
        target = snapshot / name
        item = entries[name]
        expected = item.get("lfs", {}).get("oid", item["oid"])
        if not target.exists():
            temporary = target.with_suffix(target.suffix + ".part")
            urllib.request.urlretrieve(f"https://huggingface.co/{REPO}/resolve/{revision}/{name}", temporary)
            temporary.replace(target)
        digest = sha(target)
        if item.get("lfs"):
            actual = digest
        else:
            raw = target.read_bytes()
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if actual != expected or target.stat().st_size != item["size"]:
            raise RuntimeError("Upstream file checksum/size mismatch: " + name)
        files[(Path(folder) / "snapshots" / revision / name).as_posix()] = digest
    refs = cache / "models" / folder / "refs"
    refs.mkdir(exist_ok=True)
    (refs / "main").write_text(revision)
    files[(Path(folder) / "refs/main").as_posix()] = sha(refs / "main")
    shutil.copy2(lock, cache / "requirements.semantic.lock")
    metadata = {"model": MODEL, "repository": REPO, "revision": revision,
                "fastembed": "0.9.1", "lock_sha256": sha(lock), "files": files,
                "wheels": {p.name: sha(p) for p in sorted(wheels.glob("*.whl"))},
                "inference_performed": False}
    (cache / "SEMANTIC.json").write_text(json.dumps(metadata, indent=2))
    print(json.dumps(metadata, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-download", action="store_true", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--pip", required=True, help="Existing host pip executable (download only)")
    parser.add_argument("--cache", type=Path, default=ROOT / "dist/semantic-preparation")
    args = parser.parse_args()
    prepare(args.source.resolve(), args.cache.resolve(), args.pip)