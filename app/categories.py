"""Evaluate independently configurable rule sets for user-defined categories.

A category fires when ANY/ALL of its enabled detection rules match. A disabled
or missing engine does not silently count as a negative match.
"""

import re
import subprocess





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


def _hits(rule, category, text, matches, ml_scores, *, prepared=None, compiled=None, regex_search=None, check_errors=None, native_cache=None):
    config = rule.config or {}
    if rule.kind == 'native':
        from app.native_rules import matches as native_matches
        output = []
        from app.native_rules import TEXT_CODES
        options = {k: v for k, v in config.items() if k not in ('evidence_role', 'context_scope', 'context_distance')}
        if config['detector'] in TEXT_CODES:
            raw = native_matches(text, options, cache=native_cache,
                                 internal_domains=(native_cache or {}).get('_internal_domains', ()))
            if config['detector'] in {'SECRET', 'PRIVATE_KEY'}:
                raw = raw + [h for h in matches if h.get('category') == config['detector'] and h.get('source') != 'text']
        else:
            raw = [h for h in matches if h.get('category') == config['detector'] and not h.get('detection_group')]
        for hit in raw:
            if config.get('exclude_phrases'):
                from app.text_match import excluded
                if excluded(text, hit['start'], hit['end'], config['exclude_phrases']):
                    continue
            found = _make_finding(category, rule, hit['excerpt'], 'custom-native', confidence=hit['confidence'])
            found.update(start=hit['start'], end=hit['end'], original_excerpt=hit['excerpt'],
                         native_detector=hit['category'], native_source=hit['source'],
                         native_version=hit['version'], reason=hit['reason'])
            for key in ('checksum_valid', 'verification'):
                if key in hit:
                    found[key] = hit[key]
            for key in ('visual', 'reference_id', 'filename', 'page', 'semantic'):
                if key in hit:
                    found[key] = hit[key]
            if config.get('native_risk'):
                found['original_risk'] = hit['risk']
                found['risk'] = (getattr(category, 'base_risk', hit['risk'])
                                 if getattr(category, 'override_builtin_risk', False) and hit['risk'] > 0 else hit['risk'])
                found['risk_source'] = 'category' if getattr(category, 'override_builtin_risk', False) else 'detector'
            output.append(found)
        return output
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
        output = []
        if regex_search is None:
            from app.sandbox import local_call
            try:
                spans = local_call("regex", text.encode(), config["pattern"])
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                if check_errors is not None:
                    check_errors.append(type(exc).__name__)
                return []
        else:
            spans = regex_search(text, config["pattern"])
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
    if rule.kind in {"reference", "visual", "semantic"}:
        result = []
        ids = set(config.get("reference_ids", []))
        threshold = float(config.get("min_similarity", 0.8))
        for item in matches:
            if rule.kind == 'reference' and item.get('visual'):
                continue
            if rule.kind == 'visual' and (not item.get('visual') or rule.id not in item.get('visual_rule_ids', [])):
                continue
            if rule.kind == 'semantic' and item.get('source') != 'semantic-reference':
                continue
            if rule.kind == 'visual' and config.get('method') == 'russian_docs':
                matched = item.get('visual', {}).get('method') == 'russian_docs' and item['visual'].get('doc_type') in config.get('doc_types', [])
            else:
                matched = item.get("reference_id") in ids
            if matched and item["confidence"] >= threshold:
                result.append(
                    _make_finding(
                        category, rule, item["excerpt"], 'visual-reference' if rule.kind == 'visual' else 'custom-' + rule.kind, confidence=item["confidence"]
                    )
                )
                for key in ("visual", "reference_id", "filename", 'visual_rule_ids'):
                    if key in item:
                        result[-1][key] = item[key]
                for key in ('verification', 'checksum_valid'):
                    if key in item:
                        result[-1][key] = item[key]
                if rule.kind == 'reference' and config.get('native_risk') and item.get('source') == 'document-template':
                    result[-1]['original_risk'] = item['risk']
                    result[-1]['risk'] = category.base_risk if getattr(category, 'override_builtin_risk', False) else item['risk']
                    result[-1]['risk_source'] = 'category' if getattr(category, 'override_builtin_risk', False) else 'detector'
                result[-1]['threshold'] = threshold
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


def annotate_builtin_context(groups, text, native, *, prepared=None, compiled=None, normalized=None,
                             checks=None, document_id=""):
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
    from app.check_diagnostics import rule_record
    from app.text_match import PreparedDocument
    variant_prepared = None
    for bucket in groups:
        category = bucket["category"]
        if category.mode != "builtin" or getattr(category, 'unified_rules', False) or category.id not in CONTEXT_CATEGORIES:
            continue
        base = by_category.get(category.id, [])
        if not getattr(category, "active", True):
            continue
        for rule in bucket["rules"]:
            if (not getattr(rule, "enabled", True) or getattr(rule, "deleted_at", None)
                    or rule.kind not in CONTEXT_KINDS or (rule.config or {}).get(CONTEXT_MARKER) is not True):
                continue
            if not base:
                if checks is not None:
                    checks.append(rule_record(category, rule, document_id, "skipped", "no_native_match"))
                continue
            errors = []
            matches = _hits(rule, category, text, (), {}, prepared=prepared, compiled=compiled, check_errors=errors)
            if normalized and rule.kind in CONTEXT_KINDS:
                from app.evidence import map_finding, normalization_safe_regex
                from app.text_match import excluded
                if rule.kind == "keywords" or normalization_safe_regex(rule.config.get("pattern", "")):
                    variant, spans, transforms = normalized
                    if variant_prepared is None:
                        variant_prepared = PreparedDocument(variant)
                    for item in _hits(rule, category, variant, (), {}, prepared=variant_prepared, compiled=compiled, check_errors=errors):
                        mapped = map_finding(item, text, spans, transforms)
                        if not excluded(text, mapped["start"], mapped["end"], rule.config.get("exclude_phrases", [])):
                            matches.append(mapped)
            if checks is not None:
                record = rule_record(category, rule, document_id,
                    "error" if errors else "diagnostic" if matches else "not_matched",
                    "exact_error" if errors else "", len(matches))
                if errors:
                    record["error"] = ", ".join(dict.fromkeys(errors))
                checks.append(record)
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
