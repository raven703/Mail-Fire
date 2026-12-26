"""Frozen risk settings and explanatory policy decisions (no inference)."""
from app.evidence import ALIASES, evidence_count, object_count, passport_count_details, unique_findings
from app.rule_groups import effective_groups
from policy_engine.rules import policy_matches


def risk_snapshot():
    from records.models import Category, CategoryRule
    categories = {r['id']: r for r in Category.objects.values(
        'id', 'mode', 'base_risk', 'override_builtin_risk', 'active', 'match_mode', 'combination', 'unified_rules', 'mail_directions')}
    rules = {r.pk: {'category_id': r.category_id, 'risk': r.risk, 'inherit_risk': r.inherit_risk,
                   'active': r.enabled and r.deleted_at is None,
                    'context': r.config.get('builtin_context', False) or r.config.get('evidence_role', 'detection') != 'detection', 'kind': r.kind, 'config': r.config}
             for r in CategoryRule.all_objects.all()}
    live = {}
    for r in CategoryRule.objects.order_by("priority", "created_at", "id").values("id", "category_id", "kind", "enabled"):
        live.setdefault(r["category_id"], []).append(r)
    for cid, category in categories.items():
        if category["mode"] in {"custom", "rules", "ml"} or category.get('unified_rules'):
            category["combination"] = {"groups": effective_groups(category, live.get(cid, []))}
            category["match_mode"] = "any"
    return {'categories': categories, 'rules': rules}


def policy_decision(policy, findings, direction, sender):
    conditions = policy['conditions']
    categories = {ALIASES.get(c, c) for c in conditions.get('categories', [])}
    relevant = [f for f in unique_findings(findings) if not categories or f['category'] in categories]
    threshold = conditions.get('min_risk', 0)
    filtered = conditions.get('risk_filter_enabled', True)
    accepted = [f for f in relevant if not filtered or f['risk'] >= threshold]
    matches = []
    if not policy['enabled']:
        reason = 'Политика отключена.'
    elif policy['archived']:
        reason = 'Политика архивирована.'
    elif conditions.get('direction') and direction not in conditions['direction']:
        reason = 'Направление письма не соответствует условиям политики.'
    elif conditions.get('senders') and sender not in conditions['senders']:
        reason = 'Отправитель не соответствует условиям политики.'
    elif not relevant:
        reason = 'Нет действующих обнаружений выбранных категорий: проверьте активность категории, правила и детектора.'
    elif not accepted:
        reason = f"Риск находок {max(f['risk'] for f in relevant)} ниже минимального риска политики {threshold}."
    elif object_count(accepted) < conditions.get('min_count', 1):
        reason = (f"Недостаточно объектов после фильтрации: {object_count(accepted)} "
                  f"(консервативная нижняя граница); доказательств: {evidence_count(accepted)}; "
                  f"требуется {conditions.get('min_count', 1)}.")
    elif conditions.get('category_match') == 'all' and not categories.issubset({f['category'] for f in accepted}):
        reason = 'Не все выбранные категории имеют подходящие находки после фильтрации.'
    elif policy['shadow']:
        reason = 'Условия выполнены, но политика работает в теневом режиме: инцидент не создаётся.'
    else:
        matches = policy_matches(findings, conditions)
        reason = 'Условия выполнены; находки приняты для регистрации инцидента.'
    return matches, {'policy_id': policy['id'], 'name': policy['name'], 'reason': reason,
                     'matched': bool(matches), 'risk_filter_enabled': filtered, 'min_risk': threshold,
                     'categories': list(categories), 'finding_count': evidence_count(accepted),
                      'object_count': object_count(accepted),
                     'passport_object_counts': passport_count_details(accepted)}


def configuration_warnings(conditions, snapshot=None):
    """Advisory, not a guarantee: count/AND/dynamic detector risk still apply."""
    if not conditions.get('risk_filter_enabled', True):
        return []
    snapshot = snapshot if snapshot is not None else risk_snapshot()
    threshold = conditions.get('min_risk', 0)
    selected = conditions.get('categories') or list(snapshot['categories'])
    warnings = []
    for cid in selected:
        cat = snapshot['categories'].get(cid)
        if not cat or not cat.get('active', True):
            continue
        if cat['mode'] == 'builtin' and not cat.get('override_builtin_risk'):
            continue  # Native risk can be contextual; do not invent a fixed maximum.
        rules = [r for r in snapshot['rules'].values() if r['category_id'] == cid and r['active'] and not r['context']]
        risks = [cat['base_risk'] if r['inherit_risk'] else r['risk'] for r in rules]
        if cat['mode'] == 'builtin' or (cat['mode'] == 'ml' and not risks):
            risks = [cat['base_risk']]
        below = [value for value in risks if value < threshold]
        if below:
            warnings.append({'category_id': cid, 'threshold': threshold, 'risks': sorted(set(below)),
                             'all_below': len(below) == len(risks),
                             'message': f"Риск {', '.join(map(str, sorted(set(below))))} ниже порога {threshold}. "
                                        'Эти находки сами по себе не пройдут фильтр; остальные условия политики также действуют.'})
    return warnings
