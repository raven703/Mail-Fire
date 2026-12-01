"""Stage exact document packages from the existing uv archive cache, offline."""
import argparse
import email
from pathlib import Path
import shutil


def stage(cache, destination):
    lock = Path(__file__).resolve().parents[1] / "surya/requirements.document.lock"
    required = dict(line.split("==") for line in lock.read_text().splitlines() if "==" in line)
    required = {name.replace("-", "_"): version for name, version in required.items()}
    found = {}
    for metadata in (cache / "archive-v0").glob("*/*.dist-info/METADATA"):
        value = email.message_from_string(metadata.read_text())
        name = value["Name"].lower().replace("-", "_")
        if name in required and value["Version"] == required[name]:
            found[name] = metadata.parent.parent
    missing = required.keys() - found.keys()
    if missing:
        raise ValueError("Missing cached packages (no download attempted): " + ", ".join(sorted(missing)))
    destination.mkdir(parents=True, exist_ok=False)
    for source in set(found.values()):
        shutil.copytree(source, destination, dirs_exist_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/uv")
    args = parser.parse_args()
    stage(args.cache, args.destination)