"""Vendor the canonical MICE source; Trainer must not maintain a second algorithm.

Run with --check to verify byte identity, or without it to sync from a reviewed
local MICE checkout. No network, runtime dependency on a sibling, or training.
"""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('/home/user/Mice/app/semantic_text.py'))
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    target = Path(__file__).resolve().parents[1] / 'app/semantic_text.py'
    source = args.source.read_bytes()
    if args.check:
        if target.read_bytes() != source:
            raise SystemExit('Trainer semantic_text differs from canonical MICE source')
        print('Canonical semantic_text: identical')
    else:
        target.write_bytes(source)


if __name__ == '__main__':
    main()