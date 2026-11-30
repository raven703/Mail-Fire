"""Summarize complete, unfiltered Trivy image reports without deduplicating."""

import argparse
import json
from collections import Counter
from pathlib import Path


def summarize(path):
    report = json.loads(path.read_text())
    if report.get("SchemaVersion") != 2 or "Results" not in report:
        raise ValueError(f"Not a complete Trivy v2 report: {path}")
    findings = [
        item
        for result in report["Results"]
        for item in result.get("Vulnerabilities", [])
    ]
    counts = Counter(item["Severity"] for item in findings)
    return {
        "artifact": report.get("ArtifactName"),
        "image_id": report.get("Metadata", {}).get("ImageID"),
        "severity": {
            level: counts[level]
            for level in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
        },
        "raw_findings": len(findings),
        "unique_package_version_id": len({
            (item["PkgName"], item["InstalledVersion"], item["VulnerabilityID"])
            for item in findings
        }),
        "critical_high": [
            {
                key: item.get(key, "")
                for key in (
                    "VulnerabilityID", "PkgName", "InstalledVersion",
                    "FixedVersion", "Severity", "Status", "PrimaryURL",
                )
            }
            for item in findings
            if item["Severity"] in {"CRITICAL", "HIGH"}
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps({str(path): summarize(path) for path in args.reports}, indent=2))