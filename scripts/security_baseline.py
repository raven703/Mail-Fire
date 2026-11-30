"""Summarize unmodified AppScreener CSV exports, retaining duplicate findings."""

import argparse
import csv
import hashlib
import io
import json
from collections import Counter
from pathlib import Path


def summarize(directory):
    results = {}
    for path in sorted(directory.glob("*.csv")):
        data = path.read_bytes()
        text = data.decode("utf-8-sig")
        lines = text.splitlines(keepends=True)
        header = next(i for i, line in enumerate(lines) if line.startswith("name,description,"))
        rows = list(csv.DictReader(io.StringIO("".join(lines[header:]))))
        results[path.name] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "source_metadata": "".join(lines[:header]).strip(),
            "raw_findings": len(rows),
            "severity": dict(sorted(Counter(row["severity"] for row in rows).items())),
            "unique_package_version_id": len({
                (row["package_name"], row["package_version"], row["name"])
                for row in rows
            }),
        }
    if not results:
        raise ValueError(f"No AppScreener CSV exports in {directory}")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.directory), ensure_ascii=False, indent=2))