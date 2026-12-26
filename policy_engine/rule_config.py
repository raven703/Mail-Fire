"""Native validation of the original category rule configuration contract."""

from app.categories import safe_regex


INDEPENDENT_KINDS = {"keywords", "regex", "reference", "native", "semantic"}


def validate_config(kind, config):
    if not isinstance(config, dict):
        raise ValueError('Ожидаются параметры правила')
    role = config.get('evidence_role', 'detection')
    scope = config.get('context_scope', 'attachment')
    if role not in ('detection', 'context', 'confirmation', 'required') or scope not in ('fragment', 'window', 'page', 'attachment', 'message'):
        raise ValueError('Некорректная роль или область контекста')
    distance = config.get('context_distance', 500)
    if type(distance) is not int or not 20 <= distance <= 10000:
        raise ValueError('Окно сопоставления: 20–10000 символов')
    result = _validate_config(kind, {k: v for k, v in config.items() if k not in ('evidence_role', 'context_scope', 'context_distance', 'mail_directions', 'max_attachment_chars')})
    from app.rule_scope import NEURAL_KINDS, validate_directions
    if "mail_directions" in config:
        result["mail_directions"] = validate_directions(config["mail_directions"])
    if "max_attachment_chars" in config and kind in NEURAL_KINDS:
        limit = config["max_attachment_chars"]
        if type(limit) is not int or not 0 <= limit <= 100_000_000:
            raise ValueError("Некорректный лимит текста вложения")
        if limit:
            result["max_attachment_chars"] = limit
    if config.get('builtin_context') is True:
        result['builtin_context'] = True
    for key, value, default in [('evidence_role', role, 'detection'), ('context_scope', scope, 'attachment'), ('context_distance', distance, 500)]:
        if key in config or value != default:
            result[key] = value
    standalone = config.get("independent_detection", False)
    if type(standalone) is not bool:
        raise ValueError("Самостоятельное обнаружение должно быть логическим значением")
    if standalone:
        if role != 'detection':
            raise ValueError('Контекст и подтверждение не могут обнаруживать самостоятельно')
        if kind not in INDEPENDENT_KINDS or config.get("builtin_context"):
            raise ValueError("Самостоятельное обнаружение доступно только обычным точным правилам")
        result["independent_detection"] = True
    return result


def _validate_config(kind, config):
    if kind == 'native':
        from app.native_rules import validate
        return validate(config)
    if kind == 'llm':
        from app.llm_analyzer import validate_rule
        return validate_rule(config)
    if kind == 'horizon':
        from app.horizon import validate
        return validate(config)
    def phrases(key):
        items = config.get(key, [])
        if not isinstance(items, list) or len(items) > 30 or any(
            not isinstance(value, str) or not 3 <= len(value.strip()) <= 120 for value in items
        ):
            raise ValueError("Фразы: 3–120 символов, не более 30")
        return sorted({value.strip() for value in items})

    def number(key, default, low, high, integer=False):
        value = config.get(key, default)
        if type(value) not in ({int} if integer else {int, float}) or not low <= value <= high:
            raise ValueError("Некорректное значение " + key)
        return value

    excludes = phrases("exclude_phrases")
    if kind == "regex":
        pattern = config.get("pattern", "")
        if not isinstance(pattern, str):
            raise ValueError("Ожидается строка Regex")
        safe_regex(pattern)
        return {"pattern": pattern, "exclude_phrases": excludes}
    if kind == "visual" and config.get("method") == "russian_docs":
        from app.russian_docs import DOC_TYPES, DEFAULT_THRESHOLD
        types = config.get("doc_types", [])
        if not isinstance(types, list) or not types or any(not isinstance(t, str) or t not in DOC_TYPES for t in types) or len(set(types)) != len(types):
            raise ValueError("Выберите типы документов RussianDocsOCR")
        return {"method": "russian_docs", "doc_types": sorted(types), "reference_ids": [],
                "min_similarity": number("min_similarity", DEFAULT_THRESHOLD, 0, 1), "exclude_phrases": excludes}
    if kind in {"reference", "visual", "semantic"}:
        ids = config.get("reference_ids", [])
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or any(not isinstance(value, str) for value in ids) or len(set(ids)) != len(ids):
            raise ValueError("Выберите уникальные эталоны (1–20)")
        # Typed templates historically accepted suspected SNILS at confidence
        # .45. Their migrated threshold is explicit, editable and never bypassed.
        minimum = 0 if kind == 'reference' and config.get('native_risk') is True else .5
        result = {"reference_ids": sorted(ids), "min_similarity": number("min_similarity", 0.8, minimum, 1), "exclude_phrases": excludes}
        if kind == 'reference' and 'native_risk' in config:
            if type(config['native_risk']) is not bool:
                raise ValueError('Некорректный режим штатного риска')
            if config['native_risk']:
                result['native_risk'] = True
        if kind == 'visual':
            method = config.get('method', 'combined')
            if method not in ('vector', 'combined'):
                raise ValueError('Выберите способ визуальной проверки')
            result.update(method=method, min_inliers=number('min_inliers', 8, 8, 100, True),
                          min_inlier_ratio=number('min_inlier_ratio', .35, .1, 1))
        return result
    if kind == "ml":
        result = {"exclude_phrases": excludes}
        exclusion_mode = config.get("ml_exclusion_mode", "off")
        if exclusion_mode not in ("off", "input", "evidence"):
            raise ValueError("Неизвестный способ исключения ML")
        if exclusion_mode == "evidence" and not config.get("model_sha256"):
            raise ValueError("Исключение доказательств требует конкретной модели 2HEAD")
        if exclusion_mode != "off":
            result["ml_exclusion_mode"] = exclusion_mode
        if 'allow_experimental' in config:
            if type(config['allow_experimental']) is not bool:
                raise ValueError('allow_experimental должен быть логическим')
            if config['allow_experimental']:
                if not config.get('model_sha256'):
                    raise ValueError('Experimental consent requires an exact model binding')
                result['allow_experimental'] = True
        from app.ml_thresholds import uses_model_threshold
        if 'model_thresholds' in config and type(config['model_thresholds']) is not bool:
            raise ValueError('model_thresholds должен быть логическим')
        if uses_model_threshold(config):
            result['model_thresholds'] = True
        else:
            result['min_confidence'] = number("min_confidence", 0.7, 0, 1)
        import re
        if config.get('model_sha256'):
            if not isinstance(config['model_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', config['model_sha256']):
                raise ValueError('Invalid model SHA-256')
            result['model_sha256'] = config['model_sha256']
        for key in ("legacy_ml_inference", "legacy_standalone"):
            if key in config:
                if config[key] is not True or not result.get("model_sha256"):
                    raise ValueError("Invalid migrated ML binding")
                result[key] = True
        if "legacy_model_sha256s" in config:
            hashes = config["legacy_model_sha256s"]
            if (not isinstance(hashes, list) or not 2 <= len(hashes) <= 100
                    or any(not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha) for sha in hashes)
                    or len(set(hashes)) != len(hashes) or result.get("model_sha256")):
                raise ValueError("Invalid migrated ML model set")
            result["legacy_model_sha256s"] = sorted(hashes)
        dual = config.get('dual_threshold', False)
        if type(dual) is not bool:
            raise ValueError('dual_threshold должен быть логическим')
        if dual:
            if not result.get('model_sha256') or 'min_confidence' not in result or 'context' in config:
                raise ValueError('Два порога требуют конкретной 2HEAD, ручного верхнего порога и штатных окон модели')
            result['dual_threshold'] = True
        if 'context' in config:
            from app.ml_context import validate
            if not config.get('model_sha256'):
                raise ValueError('Select an exact model for context configuration')
            result['context'] = validate(config['context'])
        return result
    if kind != "keywords":
        raise ValueError("Неизвестный тип правила")
    mode = config.get("match_type", "substring")
    if mode not in {"substring", "word", "morphology", "flexible"}:
        raise ValueError("Неизвестный режим сопоставления")
    values = phrases("phrases")
    terms = config.get("terms", [])
    if not isinstance(terms, list) or len(terms) > 30:
        raise ValueError("Не более 30 терминов")
    normalized = []
    if mode == "flexible":
        for item in terms:
            if not isinstance(item, dict) or set(item) - {"text", "weight", "required"}:
                raise ValueError("Некорректные поля термина")
            text, weight, required = item.get("text"), item.get("weight", 1), item.get("required", False)
            if not isinstance(text, str) or not 2 <= len(text.strip()) <= 120:
                raise ValueError("Длина термина: 2–120")
            if type(weight) is not int or not 1 <= weight <= 100 or type(required) is not bool:
                raise ValueError("Некорректные вес/required")
            normalized.append({"text": text.strip(), "weight": weight, "required": required})
        if not normalized:
            raise ValueError("Добавьте взвешенный термин")
    elif not values:
        raise ValueError("Добавьте ключевые фразы")
    ordered = config.get("ordered", False)
    if type(ordered) is not bool:
        raise ValueError("ordered должен быть логическим")
    return {
        "phrases": values, "match_type": mode, "terms": normalized, "exclude_phrases": excludes,
        "min_score": number("min_score", 1, 1, 1000, True),
        "window": number("window", 12, 1, 80, True), "ordered": ordered,
    }