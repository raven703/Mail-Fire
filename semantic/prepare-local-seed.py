"""Copy only the installed semantic dependency closure; never resolve/download."""
import importlib.metadata as metadata
import json
import shutil
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    output = Path(sys.argv[1])
    output.mkdir(parents=True, exist_ok=True)
    names = [line.split('==')[0] for line in (root / 'requirements.semantic.lock').read_text().splitlines()
             if '==' in line]
    inventory = {}
    for name in names:
        distribution = metadata.distribution(name)
        inventory[name] = distribution.version
        for item in distribution.files or []:
            if '..' in item.parts or item.suffix == '.pyc':
                continue
            source = Path(distribution.locate_file(item))
            target = output / item
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_file():
                shutil.copy2(source, target)
    (root / 'semantic/ubuntu-results/local-seed-packages.json').write_text(json.dumps(inventory, indent=2) + '\n')


if __name__ == '__main__':
    main()