"""Risk resolution, independent of persistence and detector confidence."""
from copy import deepcopy
from app.evidence import ALIASES


def effective_risk(rule, category):
    if (getattr(rule, 'config', None) or {}).get('builtin_context'):
        return 0
    return getattr(category, 'base_risk', 70) if getattr(rule, 'inherit_risk', False) else rule.risk


def apply_risks(findings, snapshot):
    """Apply a frozen risk configuration only to already confirmed evidence.

    Missing provenance keeps stored risk. Removed/disabled supporting rules
    cannot contribute to the maximum or resurrect an otherwise removed hit.
    """
    result = []
    for original in findings:
        hit = deepcopy(original)
        hit['category'] = ALIASES.get(hit['category'], hit['category'])
        category = snapshot.get('categories', {}).get(hit['category'], {})
        details = hit.get('supporting_rules') or [hit]
        applied = []
        for detail in details:
            source_kind = detail.get('source', hit.get('source', ''))
            detectors = snapshot.get('detectors', {})
            if source_kind in {'custom-ml', 'supervised-ml'} and not detectors.get('ml', True):
                continue
            if source_kind == 'custom-horizon' and not detectors.get('horizon', False):
                continue
            if source_kind == 'custom-llm' and not detectors.get('llm', True):
                continue
            if source_kind == 'visual-reference' and (not detectors.get('visual', True) or not detectors.get('reference', True)):
                continue
            if source_kind == 'custom-semantic' and not detectors.get('semantic', True):
                continue
            rid = detail.get('rule_id')
            rule = snapshot.get('rules', {}).get(rid)
            if rule and rule.get('kind') == 'native':
                from app.native_rules import enabled
                if not enabled(rule['config']['detector'], detectors):
                    continue
            if rule is not None:
                if not rule['active'] or rule.get('category_id') != hit['category'] or rule.get('context'):
                    continue
                if rule.get('kind') in {'native', 'reference'} and rule.get('config', {}).get('native_risk'):
                    native_risk = detail.get('original_risk', detail.get('risk', hit['risk']))
                    risk = category['base_risk'] if category.get('override_builtin_risk') and native_risk > 0 else native_risk
                    source = 'category' if category.get('override_builtin_risk') else 'detector'
                else:
                    risk = category.get('base_risk', detail.get('risk', hit['risk'])) if rule['inherit_risk'] else rule['risk']
                    source = 'category' if rule['inherit_risk'] else 'individual'
            elif detail.get('source', hit.get('source', '')).startswith('custom-'):
                # Known removed rules are included as inactive in the snapshot;
                # unknown legacy IDs retain their immutable original risk.
                risk, source = detail.get('risk', hit['risk']), 'stored'
            elif category.get('mode') == 'builtin' and category.get('override_builtin_risk') and detail.get('risk', hit['risk']) > 0:
                risk, source = category['base_risk'], 'category'
            else:
                risk, source = detail.get('risk', hit['risk']), 'detector'
            applied.append({**detail, 'risk': risk, 'risk_source': source,
                            'original_risk': detail.get('original_risk', detail.get('risk', hit['risk']))})
        if not applied:
            continue
        maximum = max(applied, key=lambda row: row['risk'])
        hit.update(risk=maximum['risk'], risk_source=maximum['risk_source'],
                   original_risk=original.get('original_risk', original['risk']),
                   category_risk=category.get('base_risk'))
        if hit.get('supporting_rules'):
            hit['supporting_rules'] = applied
            hit['rule_id'] = maximum.get('rule_id', hit.get('rule_id'))
            for key in ('historical_rule', 'rule_version', 'source', 'confidence', 'threshold', 'ml_engine', 'model_id'):
                if key in maximum:
                    hit[key] = maximum[key]
                else:
                    hit.pop(key, None)
        result.append(hit)
    return result