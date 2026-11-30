"""Saved scan/inference comparison for both optional images."""
import json
from collections import Counter
from pathlib import Path

import numpy as np


def inference(path):
    for line in reversed(path.read_text().splitlines()):
        if line.startswith('{'):
            return json.loads(line)
    raise ValueError('Missing inference result: ' + str(path))


def main():
    root = Path(__file__).resolve().parents[1]
    summary = {}
    for component in ('neural', 'semantic'):
        out = root / component / 'ubuntu-results'
        summary[component] = {}
        for variant in ('original', 'ubuntu'):
            report = json.loads((out / f'trivy-{variant}.json').read_text())
            findings = [dict(target=result['Target'], **item) for result in report['Results']
                        for item in result.get('Vulnerabilities', [])]
            counts = Counter(item['Severity'] for item in findings)
            image = json.loads((out / f'image-{variant}.json').read_text())[0]
            packages = json.loads((out / f'python-{variant}.json').read_text())
            summary[component][variant] = {
                'severity': {key: counts[key] for key in ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN')},
                'total': len(findings), 'image_id': image['Id'], 'inspect_size_bytes': image['Size'],
                'system_packages': sum(line.endswith('\tinstalled') for line in
                                       (out / f'packages-{variant}.tsv').read_text().splitlines()),
                'python_packages': len(packages['packages']), 'python': packages['python'],
                'secret_scanning': 'not performed (vulnerability-only comparison)',
                'without_fixed_version': sum(not item.get('FixedVersion') for item in findings),
            }
            if variant == 'ubuntu':
                (out / 'remaining-findings.json').write_text(json.dumps(findings, indent=2) + '\n')
        before = inference(out / 'inference-original.log')
        after = inference(out / 'inference-ubuntu.log')
        assert before['model_hashes'] == after['model_hashes']
        if component == 'neural':
            for key in ('torch', 'cuda', 'hidden_shape', 'embedding_shape'):
                assert before[key] == after[key], key
            for key in ('embedding_sample', 'rubert_scores', 'setfit_scores'):
                assert np.allclose(before[key], after[key], atol=1e-6, rtol=1e-6), key
            old = json.loads((out / 'python-original.json').read_text())['packages']
            new = json.loads((out / 'python-ubuntu.json').read_text())['packages']
            protected = [name for name in old if name.startswith(('torch', 'triton', 'cuda-', 'nvidia-'))]
            protected += ['transformers', 'sentence-transformers', 'setfit', 'datasets', 'scikit-learn', 'scipy']
            assert all(old[name] == new[name] for name in protected)
        else:
            assert np.allclose(before['vectors'], after['vectors'], atol=1e-6, rtol=1e-6)
        (out / 'inference-comparison.txt').write_text('PASS: identical model hashes; inference within 1e-6 tolerance\n')
    (root / 'neural/ubuntu-results/comparison.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()