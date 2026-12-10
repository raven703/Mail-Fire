"""Evaluate independently configurable rule sets for user-defined categories.

A category fires when ANY/ALL of its enabled detection rules match. A disabled
or missing engine does not silently count as a negative match.
"""

import re
import subprocess

MAX_FINDINGS = 200
MAX_REGEX_TEXT = 100_000




def safe_regex(pattern):
    """A deliberately narrow linear-ish regex subset for untrusted admin patterns.

    No parentheses, alternation, backreferences, lookarounds or wildcards.
    Max 120 characters, bounded {m,n} repeats only, at most 20 repetition
    tokens, no quantifiers on unbounded tokens. Not a general regex engine.
    """
    if not 1 <= len(pattern) <= 120:
        raise ValueError("Длина Regex: 1–120 символов")
    if any(c in pattern for c in "()|*+"):
        raise ValueError("Regex: группы, альтернативы и неограниченные повторы запрещены")
    if re.search(r"(?<!\\)\?", pattern):
        raise ValueError("Regex: оператор ? запрещён")
    # Reject escaped backrefs, unknown escapes, and explicit dot wildcards.
    if re.search(r"\\(?![dDwWsSbBAZ\\.\-])", pattern):
        raise ValueError("Regex: разрешены только безопасные классы и границы")
    if re.search(r"(?<!\\)\.", pattern):
        raise ValueError("Regex: универсальный символ . запрещён")
    repeats = re.findall(r"\{(\d+)(?:,(\d+))?\}", pattern)
    if len(repeats) > 20:
        raise ValueError("Regex: слишком много повторов")
    for minimum, maximum in repeats:
        hi = int(maximum or minimum)
        if hi > 32 or int(minimum) > hi:
            raise ValueError("Regex: повтор должен быть ограничен 32")
    # Reject malformed quantifiers and nested character classes.
    if pattern.count("[") != pattern.count("]"):
        raise ValueError("Regex: некорректный класс символов")
    clean = re.sub(r"\{\d+(?:,\d+)?\}", "", pattern)
    if any(c in clean for c in "{}"):
        raise ValueError("Regex: некорректные повторы")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError("Некорректное регулярное выражение") from exc




def _make_finding(category, rule, text, source, *, confidence=None):
    from app.advanced_detectors import finding
    from app.risk import effective_risk

    found = finding(
        category.id,
        source,
        text[:500],
        risk=effective_risk(rule, category),
        reason="Совпадение с пользовательским правилом: " + (rule.title or rule.kind),
    )
    found["rule_id"] = rule.id
    found["rule_version"] = getattr(rule, "version", "unspecified")
    found["historical_rule"] = {"id": rule.id, "kind": rule.kind, "title": rule.title,
                                "risk": rule.risk, "config": rule.config,
                                "version": found["rule_version"]}
    found["historical_category"] = getattr(category, "name", category.id)
    found["confidence"] = confidence
    found['category_risk'] = getattr(category, 'base_risk', None)
    found['risk_source'] = 'category' if getattr(rule, 'inherit_risk', False) else 'individual'
    found['historical_rule']['inherit_risk'] = getattr(rule, 'inherit_risk', False)
    return found


def _hits(rule, category, text, matches, ml_scores, *, prepared=None, compiled=None):
    config = rule.config or {}
    if rule.kind == "keywords":
        from app.text_match import search

        hits = search(
            text,
            mode=config.get("match_type", "substring"),
            phrases=config.get("phrases", []),
            terms=config.get("terms", []),
            window=config.get("window", 12),
            ordered=config.get("ordered", False),
            min_score=config.get("min_score", 1),
            exclude_phrases=config.get("exclude_phrases", []),
            prepared=prepared, compiled=compiled.keywords(rule) if compiled is not None else None,
        )
        output = []
        for start, end, score, confidence in hits:
            found = _make_finding(
                category, rule, text[max(0, start-40):min(len(text),end+40)], "custom-keywords",
                confidence=confidence if config.get("match_type") == "flexible" else None
            )
            found.update(start=start, end=end, original_excerpt=text[start:end], match_score=score)
            output.append(found)
        return output
    if rule.kind == "regex":
        from app.sandbox import local_call

        output = []
        try:
            spans = local_call("regex", text[:MAX_REGEX_TEXT].encode(), config["pattern"])
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            return []
        for start, end in spans:
            from app.text_match import excluded
            if excluded(text, start, end, config.get("exclude_phrases", [])):
                continue
            output.append(
                _make_finding(
                    category, rule, text[max(0, start - 40) : end + 40], "custom-regex"
                )
            )
            output[-1].update(start=start, end=end, original_excerpt=text[start:end])
            if len(output) >= 10:
                break
        return output
    if rule.kind == "reference":
        result = []
        ids = set(config.get("reference_ids", []))
        threshold = float(config.get("min_similarity", 0.8))
        for item in matches:
            if item["reference_id"] in ids and item["confidence"] >= threshold:
                result.append(
                    _make_finding(
                        category, rule, item["excerpt"], "custom-reference", confidence=item["confidence"]
                    )
                )
        return result
    if rule.kind == "ml":
        from app.ml_thresholds import effective_threshold
        prediction = ml_scores.get(category.id)
        predictions = prediction if isinstance(prediction, list) else [prediction] if prediction else []
        predictions = [p for p in predictions if
                       (not config.get('model_sha256') or p.get('model_sha256') == config['model_sha256'])
                       and (p.get('rule_id') == rule.id if config.get('model_sha256') else not p.get('rule_id'))]
        output = []
        for p in predictions:
            threshold, source = effective_threshold(config, p)
            if p['confidence'] < threshold:
                continue
            output.append(dict(_make_finding(category, rule, "", "custom-ml", confidence=p["confidence"]),
                     ml_engine=p.get("engine"), model_id=p.get("model_id"),
                     model_sha256=p.get('model_sha256'), fragments=p.get('fragments', []),
                     excerpt=max(p.get('fragments', []), key=lambda c: c['score'], default={}).get('excerpt', ''),
                      threshold=threshold, threshold_source=source))
        return output
    if rule.kind == "llm":
        prediction = ml_scores.get("llm:" + rule.id)
        if prediction and prediction["confidence"] >= float(config.get("min_confidence", .75)):
            return [llm_finding(category, rule, prediction)]
        return []
    if rule.kind == "horizon":
        prediction = ml_scores.get("horizon:" + rule.id)
        if (
            prediction
            and prediction["matched"]
        ):
            return [{**_make_finding(category, rule, prediction["excerpt"], "custom-horizon", confidence=prediction["confidence"]),
                     **{k:v for k,v in prediction.items() if k not in {"matched"}}}]
        return []
    return []


def llm_finding(category, rule, prediction):
    hit = _make_finding(category, rule, "", "custom-llm", confidence=prediction["confidence"])
    hit.update(reason=prediction.get("reason", ""), llm_model=prediction.get("model", ""),
               threshold=rule.config.get("min_confidence", .75))
    return hit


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


def custom_findings(session, text, *, references=(), ml_scores=None, available_engines=None):
    """Evaluate category logic once, after all evidence sources are collected.

    references items: reference_id, confidence, excerpt.
    An unknown/unavailable engine suppresses ALL-mode categories (fail-closed
    for detecting, not proof that text is safe).
    """
    return evaluate_groups(
        rules_for(session).values(), text, references=references,  # noqa: F821 - retained legacy API, unused by Django
        ml_scores=ml_scores, available_engines=available_engines,
    )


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
    for bucket in groups:
        category, rules = bucket["category"], bucket["rules"]
        if not getattr(category, "active", True) or category.mode in {"builtin", "label"}:
            continue
        if category.match_mode == 'priority':
            from copy import copy
            independent_category = copy(category)
            independent_category.match_mode = "any"
            independent_rules = [r for r in rules if r.kind in {"keywords", "regex", "reference"}
                                 and r.config.get("independent_detection") is True]
            independent_hits = evaluate_groups([{"category": independent_category, "rules": independent_rules}],
                text, references=references, ml_scores=ml_scores, available_engines=available_engines,
                normalized=normalized, compiled=compiled, prepared=prepared) if independent_rules else []
            result.extend({**hit, "confirmation": "independent"} for hit in independent_hits)
            result.extend(_priority(bucket, text, references, ml_scores, available_engines, prepared, compiled)[:30])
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
            rule_hits = _hits(rule, category, text, references, ml_scores, prepared=prepared, compiled=compiled)
            if normalized and rule.kind in {"keywords", "regex"}:
                from app.evidence import map_finding, normalization_safe_regex
                variant, spans, transforms = normalized
                if rule.kind == "keywords" or normalization_safe_regex(rule.config.get("pattern", "")):
                    for hit in _hits(rule, category, variant, references, ml_scores, prepared=variant_prepared, compiled=compiled):
                        mapped = map_finding(hit, text, spans, transforms)
                        from app.text_match import excluded
                        if not excluded(text, mapped["start"], mapped["end"], rule.config.get("exclude_phrases", [])):
                            rule_hits.append(mapped)
            if not rule_hits:
                all_good = False
            decisions[rule.id] = {'available': True, 'matched': bool(rule_hits),
                                  'score': max((h.get('confidence') if h.get('confidence') is not None else 1.
                                                for h in rule_hits), default=None)}
            hits.extend(rule_hits)
            if rule.kind in {"keywords", "regex", "reference"} and rule.config.get("independent_detection") is True:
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


def annotate_builtin_context(groups, text, native, *, prepared=None, compiled=None, normalized=None):
    """Supplement native text findings; never create or upgrade a native hit.

    The supplemental match belongs to the same MIME document. Its configured
    risk, if any, is not a policy threshold and its span is not new evidence.
    Invalid/suspected native identifiers retain their native verification.
    """
    from app.category_catalog import CONTEXT_CATEGORIES, CONTEXT_KINDS, CONTEXT_MARKER
    from app.evidence import ALIASES
    by_category = {}
    for hit in native:
        key = ALIASES.get(hit["category"], hit["category"])
        by_category.setdefault(key, []).append(hit)
    if not by_category:
        return
    from app.text_match import PreparedDocument
    variant_prepared = None
    for bucket in groups:
        category = bucket["category"]
        if category.mode != "builtin" or category.id not in CONTEXT_CATEGORIES:
            continue
        base = by_category.get(category.id, [])
        if not base or not getattr(category, "active", True):
            continue
        for rule in bucket["rules"]:
            if (not getattr(rule, "enabled", True) or getattr(rule, "deleted_at", None)
                    or rule.kind not in CONTEXT_KINDS or (rule.config or {}).get(CONTEXT_MARKER) is not True):
                continue
            matches = _hits(rule, category, text, (), {}, prepared=prepared, compiled=compiled)
            if normalized and rule.kind in CONTEXT_KINDS:
                from app.evidence import map_finding, normalization_safe_regex
                from app.text_match import excluded
                if rule.kind == "keywords" or normalization_safe_regex(rule.config.get("pattern", "")):
                    variant, spans, transforms = normalized
                    if variant_prepared is None:
                        variant_prepared = PreparedDocument(variant)
                    for item in _hits(rule, category, variant, (), {}, prepared=variant_prepared, compiled=compiled):
                        mapped = map_finding(item, text, spans, transforms)
                        if not excluded(text, mapped["start"], mapped["end"], rule.config.get("exclude_phrases", [])):
                            matches.append(mapped)
            # Attach only matches that overlap the native occurrence. Context
            # elsewhere in the same document must not label unrelated numbers.
            for hit in base:
                a, b = hit.get("start", 0), hit.get("end", 0)
                if b <= a:
                    continue
                entries = hit.get("context_matches", [])
                for match in matches[:30]:
                    if max(a, match.get("start", 0)) >= min(b, match.get("end", 0)):
                        continue
                    entry = {k: match[k] for k in ("rule_id", "rule_version", "historical_rule",
                             "source", "start", "end", "excerpt", "original_excerpt",
                             "match_score", "normalization") if k in match}
                    if entry not in entries and len(entries) < 30:
                        entries.append(entry)
                if entries:
                    hit["context_matches"] = entries
