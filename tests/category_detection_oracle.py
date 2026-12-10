"""Pre-transition category results for parity and rule-contract tests."""

from app.categories import _hits, _make_finding, llm_finding

MAX_FINDINGS = 200


def _priority(bucket, text, references, ml_scores, available, prepared, compiled):
    from app.detector_combination import decide, validate
    category = bucket['category']
    rules = {r.id: r for r in bucket['rules'] if getattr(r, 'enabled', True) and not getattr(r, 'deleted_at', None)}
    try:
        config = validate(getattr(category, 'combination', {}), rules)
    except ValueError:
        return []
    scores, evidence = {}, {}
    for key in ('leader', 'supporter'):
        rule = rules[config[key]]
        if rule.kind not in available:
            continue
        if rule.kind == 'ml':
            values = ml_scores.get(category.id, [])
            values = values if isinstance(values, list) else [values]
            values = [p for p in values if p and
                      (not rule.config.get('model_sha256') or p.get('model_sha256') == rule.config['model_sha256'])
                      and (p.get('rule_id') == rule.id if rule.config.get('model_sha256') else not p.get('rule_id'))]
            if not values:
                continue
            best = max(values, key=lambda p: p['confidence'])
            score = best['confidence']
            hit = dict(_make_finding(category, rule, '', 'custom-ml', confidence=score),
                       model_id=best.get('model_id'), ml_engine=best.get('engine'),
                       model_sha256=best.get('model_sha256'), fragments=best.get('fragments', []))
        elif rule.kind == 'llm':
            prediction = ml_scores.get('llm:' + rule.id)
            if prediction is None:
                continue
            score = prediction['confidence']
            hit = llm_finding(category, rule, prediction)
        elif rule.kind == 'horizon':
            prediction = ml_scores.get('horizon:' + rule.id)
            if not prediction:
                continue
            score = prediction['confidence']
            hit = {**_make_finding(category, rule, prediction.get('excerpt', ''), 'custom-horizon', confidence=score),
                   **{k: v for k, v in prediction.items() if k != 'matched'}}
        else:
            hits = _hits(rule, category, text, references, ml_scores, prepared=prepared, compiled=compiled)
            score = max((h.get('confidence') if h.get('confidence') is not None else 1. for h in hits), default=0.)
            hit = hits[0] if hits else None
        scores[rule.id], evidence[rule.id] = score, hit
    matched, reason = decide(scores, config)
    if not matched:
        return []
    output = []
    for identifier in (config['leader'], config['supporter']):
        if identifier == config['supporter'] and reason == 'leading_above_upper':
            continue
        hit = evidence.get(identifier)
        if hit:
            output.append({**hit, 'combination': {'mode': 'priority', 'config': config, 'scores': scores, 'reason': reason}})
    return output



def evaluate_groups(groups, text, *, references=(), ml_scores=None, available_engines=None, normalized=None, compiled=None, prepared=None):
    """Persistence-independent rule evaluation shared by native Django and reference app."""
    from app.text_match import CompiledRuleSet, PreparedDocument
    prepared = prepared if prepared is not None else PreparedDocument(text)
    variant_prepared = PreparedDocument(normalized[0]) if normalized else None
    compiled = compiled if compiled is not None else CompiledRuleSet()
    result = []
    ml_scores = ml_scores or {}
    if available_engines is None:
        available_engines = {"keywords", "regex", "reference", "ml"}

    def rule_evidence(rule, category):
        hits = _hits(rule, category, text, references, ml_scores, prepared=prepared, compiled=compiled)
        if normalized and rule.kind in {"keywords", "regex"}:
            from app.evidence import map_finding, normalization_safe_regex
            from app.text_match import excluded
            variant, spans, transforms = normalized
            if rule.kind == "keywords" or normalization_safe_regex(rule.config.get("pattern", "")):
                for hit in _hits(rule, category, variant, references, ml_scores, prepared=variant_prepared, compiled=compiled):
                    mapped = map_finding(hit, text, spans, transforms)
                    if not excluded(text, mapped["start"], mapped["end"], rule.config.get("exclude_phrases", [])):
                        hits.append(mapped)
        return hits

    def independent(rule):
        return (rule.kind in {"keywords", "regex", "reference"}
                and rule.config.get("independent_detection") is True
                and not rule.config.get("builtin_context"))

    for bucket in groups:
        category, rules = bucket["category"], bucket["rules"]
        if not getattr(category, "active", True) or category.mode in {"builtin", "label"}:
            continue
        if category.match_mode == 'priority':
            result.extend(_priority(bucket, text, references, ml_scores, available_engines, prepared, compiled)[:30])
            independent_hits = [hit for rule in rules if independent(rule) and rule.kind in available_engines
                                and getattr(rule, "enabled", True) and not getattr(rule, "deleted_at", None)
                                for hit in rule_evidence(rule, category)]
            result.extend({**hit, "confirmation": "independent"} for hit in independent_hits[:30])
            if len(result) >= MAX_FINDINGS:
                return result[:MAX_FINDINGS]
            continue
        hits = []
        independent_hits = []
        decisions = {}
        all_good = True
        for rule in rules:
            if not getattr(rule, "enabled", True) or getattr(rule, "deleted_at", None):
                continue
            if rule.kind not in available_engines or (
                    rule.kind == 'llm' and 'llm:' + rule.id not in ml_scores):
                all_good = False
                decisions[rule.id] = {'available': False, 'matched': False}
                continue
            rule_hits = rule_evidence(rule, category)
            if not rule_hits:
                all_good = False
            decisions[rule.id] = {'available': True, 'matched': bool(rule_hits),
                                  'score': max((h.get('confidence') if h.get('confidence') is not None else 1.
                                                for h in rule_hits), default=None)}
            hits.extend(rule_hits)
            if independent(rule):
                independent_hits.extend(rule_hits)
        if hits and (category.match_mode == "any" or all_good):
            result.extend({**h, 'combination': {'mode': category.match_mode, 'scores': decisions,
                           'reason': 'any_detector_matched' if category.match_mode == 'any' else 'all_selected_matched'}}
                          for h in hits[:30])
        elif independent_hits:
            result.extend({**h, 'confirmation': 'independent'} for h in independent_hits[:30])
        if len(result) >= MAX_FINDINGS:
            return result[:MAX_FINDINGS]
    return result
