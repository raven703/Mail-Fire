import json

import pytest

from scripts.security_scan_summary import summarize


def test_preserves_duplicate_findings(tmp_path):
    finding = {
        "PkgName": "example", "InstalledVersion": "1", "Severity": "HIGH",
        "VulnerabilityID": "CVE-test",
    }
    path = tmp_path / "scan.json"
    path.write_text(json.dumps({
        "SchemaVersion": 2, "Results": [{"Vulnerabilities": [finding, finding]}],
    }))
    result = summarize(path)
    assert result["raw_findings"] == 2
    assert result["unique_package_version_id"] == 1
    assert result["severity"]["HIGH"] == 2
    assert len(result["critical_high"]) == 2


def test_rejects_incomplete_report(tmp_path):
    path = tmp_path / "scan.json"
    path.write_text('{"SchemaVersion": 2}')
    with pytest.raises(ValueError, match="complete Trivy"):
        summarize(path)