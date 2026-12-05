"""Opt-in, read-only benchmark against locally installed trusted artifacts.

Run inside baseline and candidate neural images with the same DB and arguments.
Does not modify messages, models, thresholds or publication state.
"""
import argparse
import hashlib
import json
import os
import resource
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['baseline', 'candidate'], required=True)
    parser.add_argument('--letters', type=int, default=20)
    parser.add_argument('--models', nargs='+', required=True)
    args = parser.parse_args()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mice.settings')
    import django
    django.setup()
    import torch
    torch.set_num_threads(1)
    from django.db import connection
    from app.ml_engines import infer_binary

    metadata = []
    with connection.cursor() as cursor:
        for pk in args.models:
            cursor.execute('SELECT engine, category_id, metrics, octet_length(artifact) FROM ml_models WHERE id=%s', [pk])
            engine, category, metrics, size = cursor.fetchone()
            if isinstance(metrics, str):
                metrics = json.loads(metrics)
            metadata.append((pk, engine, category, metrics, size))
    timings, scores, reads, traffic = [], [], 0, 0
    started = time.monotonic()
    for index in range(args.letters):
        tick = time.monotonic()
        # Identical inputs in both processes, no SMTP or policy writes.
        text = f'Коллеги, встреча перенесена на завтра. Номер письма {index}. Обсудим план работ.'
        values = []
        # Isolated worker comparison: both modes use the same selected models.
        # Baseline simulates the worker's per-letter archive retrieval. The
        # coordinator's additional eager reads are covered by SQL tests, not
        # included here (so traffic savings are a conservative comparison).
        sources = []
        for pk, engine, category, metrics, size in metadata:
            if args.mode == 'baseline':
                with connection.cursor() as cursor:
                    cursor.execute('SELECT artifact FROM ml_models WHERE id=%s', [pk])
                    source = bytes(cursor.fetchone()[0])
                if hashlib.sha256(source).hexdigest() != metrics['artifact_sha256']:
                    raise ValueError('Artifact checksum mismatch')
                reads += 1
                traffic += len(source)
            else:
                from app.model_cache import ArtifactRef
                source = ArtifactRef(metrics['artifact_sha256'], size)
            sources.append(source)
        for source, (_, engine, category, metrics, size) in zip(sources, metadata):
            options = (dict(text_mode='windows', context_size=128, overlap=.5,
                            include_subject=True, aggregation='top2_mean', semantics='body-windows-b1000-v1')
                       if category == 'pack-ru2-pricing' else None)
            result = infer_binary(source, text, category, metrics['threshold'],
                                  options=options, subject='Рабочая встреча')
            values.append(result['confidence'])
        del source, sources
        scores.append(values)
        timings.append(time.monotonic() - tick)
    result = {'mode': args.mode, 'letters': args.letters, 'models': args.models,
              'seconds': time.monotonic() - started, 'cold_seconds': timings[0],
              'warm_mean_seconds': sum(timings[1:]) / max(1, len(timings) - 1),
              'peak_rss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
              'scores': scores, 'artifact_queries': reads, 'artifact_bytes': traffic}
    if args.mode == 'candidate':
        from app.model_cache import cache
        result['cache'] = cache.stats()
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()