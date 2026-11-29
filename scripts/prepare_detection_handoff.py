"""Assemble explicit runtime-only release assets outside the source tree.

Not imported by MICE. No datasets, base models, Horizon, checkpoints or Trainer
are copied. Settings are review candidates and every category/rule defaults OFF.
"""
import argparse
import hashlib
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--models', type=Path, required=True)
    parser.add_argument('--research', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    from app.trainer_package import inspect_package, write_package
    args.output.mkdir(parents=True, exist_ok=False)
    models, bindings = [], []
    metadata = {}
    for number in range(1, 6):
        folder = args.models / f'model-{number}'
        meta = json.loads((folder / 'training.json').read_text())
        raw = (folder / meta['artifact']).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == meta['artifact_sha256']
        # Ship only runtime compatibility information, not training/evaluation data.
        metrics = {'labels': meta['metrics']['labels']}
        if meta['engine'] == 'tfidf':
            metrics['thresholds'] = meta['metrics']['thresholds']
        else:
            metrics['threshold'] = meta['metrics']['threshold']
        entry = dict(format=1, engine=meta['engine'], category_id=meta['category_id'],
                     metrics=metrics, categories=metrics['labels'],
                     thresholds=metrics.get('thresholds', [metrics.get('threshold')]),
                     eligible=meta['eligible'], versions=meta['versions'])
        models.append((entry, raw))
        bindings.append(dict(sha256=meta['artifact_sha256'], engine=meta['engine'], category_id=meta['category_id'],
                             labels=metrics['labels'], format=1, versions=meta['versions']))
        metadata[number] = meta
    manifest = write_package(args.output / 'models.zip', models,
        {'purpose': 'Native MICE runtime handoff; five frozen B6000 models; no training data',
         'models': [{'engine': b['engine'], 'category_id': b['category_id'], 'sha256': b['sha256']} for b in bindings]})
    assert len(inspect_package(args.output / 'models.zip')['models']) == 5
    source = json.loads((ROOT / 'config/rulepacks/ru4_candidate.json').read_text())
    research = json.loads((args.research / 'detection-config.json').read_text())
    categories, rules = [], []
    labels = metadata[1]['metrics']['labels']
    for cat in source['categories']:
        if cat['id'] not in labels:
            continue
        categories.append({k: cat[k] for k in ('id', 'name', 'group_name', 'description', 'match_mode')} |
                          dict(mode='custom', active=False, combination={}, keywords=[]))
        for index, rule in enumerate(cat['rules']):
            base = ('kind', 'title', 'risk', 'priority', 'enabled')
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'mice-ru4/'+cat['id']+'/'+str(index))),
                category_id=cat['id'], **{k: rule[k] for k in base if k != 'enabled'}, enabled=False,
                config={k: v for k, v in rule.items() if k not in base}))
    for number, meta in metadata.items():
        for category in meta['metrics']['labels']:
            config = dict(model_sha256=meta['artifact_sha256'], min_confidence=.7)
            title = 'B6000 TF-IDF / Logistic Regression (whole legacy text)'
            if number != 1:
                selected = research['models'][f'model-{number}']['selected']['single']
                assert research['models'][f'model-{number}']['model_sha256'] == meta['artifact_sha256']
                assert selected['feature'].startswith('paragraph.')
                parts = selected['feature'].split('.')
                config.update(min_confidence=selected['threshold'], context=dict(text_mode='paragraph',
                    context_size=2048 if meta['engine'] == 'setfit' else 512,
                    overlap=.5, include_subject=parts[1] == 'subject', aggregation=parts[-1]))
                title = f"B6000 {meta['engine']} / v3 paragraph candidate (review before enabling)"
            else:
                config['min_confidence'] = meta['metrics']['thresholds'][meta['metrics']['labels'].index(category)]
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f'mice-b6000/{number}/{category}')),
                category_id=category, kind='ml', title=title, risk=50, priority=200+number, enabled=False, config=config))
    hypotheses = json.loads((ROOT / 'config/experiments/ru4_horizon_candidates.json').read_text())
    for category, variants in hypotheses.items():
        for name, config in variants.items():
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f'mice-horizon-ru4/{category}/{name}')),
                category_id=category, kind='horizon', title='Horizon candidate: '+name, risk=50,
                priority=300, enabled=False, config=config))
    pack = dict(schema='mice-detection-settings', version=1, categories=categories, rules=rules,
                models=bindings, settings={})
    (args.output / 'detection-settings.json').write_text(json.dumps(pack, ensure_ascii=False, indent=2))
    (args.output / 'model-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    for name in ('models.zip', 'detection-settings.json', 'model-manifest.json'):
        path = args.output / name
        print(name, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()