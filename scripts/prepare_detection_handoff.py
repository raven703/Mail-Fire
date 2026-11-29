"""Assemble explicit runtime-only release assets outside the source tree.

Not imported by MICE. No datasets, base models, Horizon, checkpoints or Trainer
are copied. RC2 activates only the user-selected frozen defaults and RU4 rules.
"""
import argparse
import hashlib
import json
import shutil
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
    parser.add_argument('--locked-pricing', type=Path, required=True)
    parser.add_argument('--reuse-models', type=Path, required=True)
    args = parser.parse_args()
    from app.trainer_package import inspect_package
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
    # Reuse RC1 container bytes as well as unchanged individual model artifacts.
    manifest = inspect_package(args.reuse_models)
    assert [m['artifact_sha256'] for m in manifest['models']] == [b['sha256'] for b in bindings]
    shutil.copyfile(args.reuse_models, args.output / 'models.zip')
    assert len(inspect_package(args.output / 'models.zip')['models']) == 5
    source = json.loads((ROOT / 'config/rulepacks/ru4_candidate.json').read_text())
    research = json.loads((args.research / 'detection-config.json').read_text())
    locked = json.loads(args.locked_pricing.read_text())
    pricing = locked['standalone_pricing']['RuBERT.tokens128.subject+fragment.top2_mean@f1']
    assert pricing['threshold'] == 0.002263581147417426
    categories, rules = [], []
    for cat in source['categories']:
        categories.append({k: cat[k] for k in ('id', 'name', 'group_name', 'description', 'match_mode')} |
                          dict(mode='custom', active=True, combination={}, keywords=[]))
        for index, rule in enumerate(cat['rules']):
            base = ('kind', 'title', 'risk', 'priority', 'enabled')
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'mice-ru4/'+cat['id']+'/'+str(index))),
                category_id=cat['id'], **{k: rule[k] for k in base if k != 'enabled'},
                enabled=rule['enabled'] and cat['id'] not in metadata[1]['metrics']['labels'],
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
                title = f"B6000 {meta['engine']} / frozen v3 paragraph"
                if number == 5:
                    config.update(min_confidence=pricing['threshold'], context=dict(text_mode='windows',
                        context_size=128, overlap=.5, include_subject=True, aggregation='top2_mean',
                        semantics='body-windows-b1000-v1'))
                    title = 'B6000 RuBERT / B500-locked B1000 body128 subject top2_mean'
            else:
                config['min_confidence'] = meta['metrics']['thresholds'][meta['metrics']['labels'].index(category)]
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f'mice-b6000/{number}/{category}')),
                category_id=category, kind='ml', title=title, risk=70, priority=200+number,
                enabled=number in {2, 5}, config=config))
    hypotheses = json.loads((ROOT / 'config/experiments/ru4_horizon_candidates.json').read_text())
    for category, variants in hypotheses.items():
        for name, config in variants.items():
            rules.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f'mice-horizon-ru4/{category}/{name}')),
                category_id=category, kind='horizon', title='Horizon candidate: '+name, risk=50,
                priority=300, enabled=False, config=config))
    from app.category_catalog import LEGACY_ALIASES
    condition_keys = ('senders', 'min_risk', 'direction', 'min_count', 'categories', 'category_match')
    policies = []
    for spec in source['policies']:
        conditions = {k: spec[k] for k in condition_keys}
        conditions['categories'] = list(dict.fromkeys(LEGACY_ALIASES.get(c, c) for c in conditions['categories']))
        policies.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'mice-ru4-policy/'+spec['name'])),
            name=spec['name'], enabled=True, shadow=False, archived=False, priority=spec['priority'], conditions=conditions))
    provenance = dict(financial=research['models']['model-2']['selected']['single'], pricing=pricing,
        financial_config_sha256=hashlib.sha256((args.research/'detection-config.json').read_bytes()).hexdigest(),
        pricing_lock_sha256=hashlib.sha256(args.locked_pricing.read_bytes()).hexdigest(),
        pricing_semantics='B1000 source_spans: 128 body tokens stride64, original source retokenization with subject, limit512; bounded safe budget limit-prefix-specials-2',
        preprocessing='Native inference document body/subject; strip only in context fragmentation; existing normalizer retained',
        quality='User-selected diagnostic candidates, not independent 95% quality guarantee')
    pack = dict(schema='mice-detection-settings', version=2, categories=categories, rules=rules,
                models=bindings, policies=policies, settings={'detectors': {'ml': True}},
                managed_pack=dict(name='RU4', version=2,
                    source_sha256=hashlib.sha256((ROOT/'config/rulepacks/ru4_candidate.json').read_bytes()).hexdigest(),
                    provenance=provenance))
    (args.output / 'detection-settings.json').write_text(json.dumps(pack, ensure_ascii=False, indent=2))
    handoff_manifest = {**manifest, 'handoff': dict(release='mice-detection-20261129-rc2',
        settings_schema=2, categories=12, policies=8, selected_rules=[r for r in rules if r['kind'] == 'ml' and r['enabled']],
        provenance=provenance, models_zip_sha256=hashlib.sha256((args.output/'models.zip').read_bytes()).hexdigest(),
        optional_horizon='Not included or required for selected defaults')}
    (args.output / 'model-manifest.json').write_text(json.dumps(handoff_manifest, ensure_ascii=False, indent=2))
    for name in ('models.zip', 'detection-settings.json', 'model-manifest.json'):
        path = args.output / name
        print(name, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == '__main__':
    main()