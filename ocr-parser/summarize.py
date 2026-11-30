"""Summarize OCR comparison and verify unchanged model bytes and recognition."""
import json
from collections import Counter
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent / 'ubuntu-results'
    metrics = {}
    functional = {}
    for variant in ('original', 'ubuntu'):
        report = json.loads((root / f'trivy-{variant}.json').read_text())
        findings = [dict(target=result['Target'], **{
            key: item.get(key, '') for key in (
                'VulnerabilityID', 'PkgName', 'InstalledVersion', 'FixedVersion', 'Severity', 'Status'
            )
        }) for result in report['Results'] for item in result.get('Vulnerabilities', [])]
        counts = Counter(item['Severity'] for item in findings)
        image = json.loads((root / f'image-{variant}.json').read_text())[0]
        packages = json.loads((root / f'python-{variant}.json').read_text())
        functional[variant] = json.loads((root / f'functional-{variant}.log').read_text().splitlines()[-1])
        metrics[variant] = {
            'image_id': image['Id'], 'inspect_size_bytes': image['Size'],
            'dpkg_packages': sum(line.endswith('\tinstalled') for line in
                                 (root / f'packages-{variant}.tsv').read_text().splitlines()),
            'python_packages': len(packages['packages']), 'python': packages['python'],
            'severity': {key: counts[key] for key in ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN')},
            'findings': len(findings),
            'secrets': sum(len(result.get('Secrets', [])) for result in report['Results']),
            'ocr_cases_passed': len(functional[variant]['ocr']),
        }
        if variant == 'ubuntu':
            (root / 'remaining-findings.json').write_text(json.dumps(findings, indent=2) + '\n')
    assert functional['original']['models'] == functional['ubuntu']['models'], 'Model bytes changed'
    assert functional['original']['ocr'] == functional['ubuntu']['ocr'], 'Recognition output changed'
    (root / 'metrics.json').write_text(json.dumps(metrics, indent=2) + '\n')
    print(json.dumps(metrics, indent=2))


if __name__ == '__main__':
    main()