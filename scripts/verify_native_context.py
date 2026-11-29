"""Developer-only parity check against existing v3 results; never calibrates.

Runs the production app.ml_context implementation on preserved B500 scores.
Inputs and full texts remain outside Git and release assets.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--models', type=Path, required=True)
    parser.add_argument('--research', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rows', type=int, default=3)
    args = parser.parse_args()
    import torch

    from app.ml_context import predict
    from app.ml_engines import _load_binary
    torch.set_num_threads(2)
    checks = []
    for number in range(2, 6):
        folder = args.models / f'model-{number}'
        metadata = json.loads((folder / 'training.json').read_text())
        raw = (folder / metadata['artifact']).read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        assert sha == metadata['artifact_sha256']
        _, model, tokenizer = _load_binary(sha, raw)
        engine = metadata['engine']
        if engine == 'setfit':
            model.model_body.to('cuda').eval()
        else:
            model.to('cuda').eval()
        saved = [json.loads(s) for s in (args.research / f'model-{number}-development-raw.jsonl').read_text().splitlines()]
        # Include short and longest existing development texts; no diagnostic use.
        rows = saved[:args.rows] + [max(saved, key=lambda r: r['body_tokens'])]
        for row in rows:
            for size in (128, 256, 512, 768, 1024, 1536, 2048):
                for subject in (False, True):
                    for mode in ('whole', 'windows', 'paragraph'):
                        if mode == 'paragraph' and size != (2048 if engine == 'setfit' else 512):
                            continue
                        for aggregation in ('max', 'top2_mean') if mode != 'whole' else ('max',):
                            options = dict(text_mode=mode, context_size=size, overlap=.5,
                                           include_subject=subject, aggregation=aggregation)
                            score, fragments, limit = predict(model, tokenizer, engine, row['body'], row['subject'], options)
                            theme = 'subject' if subject else 'body'
                            key = f'{size}.{theme}.whole' if mode == 'whole' else (
                                f'paragraph.{theme}.windows.{aggregation}' if mode == 'paragraph'
                                else f'{size}.{theme}.windows.{aggregation}')
                            expected = row['scores'][key]
                            delta = abs(score - expected)
                            assert delta < 2e-5, (number, row['id'], key, score, expected, delta)
                            checks.append(dict(model=number, row=row['id'], feature=key, delta=delta,
                                               fragments=len(fragments), limit=limit))
        print(f'model-{number}: parity OK', flush=True)
    report = dict(status='passed', device='cuda', dtype='float32', tolerance=2e-5,
                  evaluations=len(checks), maximum_absolute_error=max(c['delta'] for c in checks), checks=checks)
    with args.output.open('x') as stream:
        json.dump(report, stream, indent=2)
    print(f"PASS: {len(checks)} evaluations; max delta {report['maximum_absolute_error']}")


if __name__ == '__main__':
    main()