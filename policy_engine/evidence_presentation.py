"""Presentation of stored detection evidence; does not re-run detectors."""
import math


METHODS = {
    'rubert-multitask': 'Multi-task RuBERT',
    "keywords": "Ключевые слова", "regex": "Регулярное выражение",
    "reference": "Эталонные документы", "ml": "Машинное обучение",
    "horizon": "Horizon", "llm": "Языковая модель",
    "custom-keywords": "Ключевые слова", "custom-regex": "Регулярное выражение",
    "custom-reference": "Эталонные документы", "semantic-reference": "Семантическое сходство",
    "visual-reference": "Визуальный эталон", "document-template": "Текстовый шаблон документа",
    "custom-ml": "Машинное обучение", "supervised-ml": "Машинное обучение",
    "custom-horizon": "Horizon", "custom-llm": "Языковая модель",
    "text": "Статическое правило", "rubert": "RuBERT", "setfit": "SetFit", "tfidf": "TF-IDF",
}
CONTEXTUAL = {"custom-ml", "supervised-ml", "custom-horizon", "custom-llm",
              "custom-reference", "semantic-reference", "visual-reference", "document-template"}
MODES = {"any": "Любое правило (OR)", "all": "Все правила (AND)", "priority": "Приоритетное обнаружение"}
REASONS = {
    "any_detector_matched": "Сработало хотя бы одно включённое правило.",
    "all_selected_matched": "Сработали все включённые правила.",
    "leading_above_upper": "Ведущее правило достигло верхнего порога. Подтверждение не требуется.",
    "confirmation_required": "Ведущее правило достигло нижнего порога, подтверждающее правило достигло своего порога.",
    "leading_below_lower": "Оценка ведущего правила ниже нижнего порога.",
    "leading_detector_unavailable": "Оценка ведущего правила недоступна.",
}


def method_label(value):
    return METHODS.get(value, value or "Не указан")


def score_text(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return "—"
    return f"{value:.3f}".rstrip("0").rstrip(".").replace(".", ",")


def configuration_labels(analysis):
    categories, rules = {}, {}
    for group in (analysis or {}).get("configuration_snapshot", {}).get("groups", []):
        category = group.get("category", {})
        categories[category.get("id")] = category.get("name") or category.get("id")
        for rule in group.get("rules", []):
            rules[rule.get("id")] = rule
    return categories, rules


def combination_display(finding, rules=None):
    combo = finding.get("combination")
    if not isinstance(combo, dict):
        return None
    rules = dict(rules or {})
    own = finding.get("historical_rule")
    if isinstance(own, dict) and finding.get("rule_id"):
        rules.setdefault(finding["rule_id"], own)
    config, scores = combo.get("config") or {}, combo.get("scores") or {}
    if not isinstance(config, dict) or not isinstance(scores, dict):
        return None
    priority = combo.get("mode") == "priority"
    ids = list(dict.fromkeys([config[k] for k in ("leader", "supporter")
                              if isinstance(config.get(k), str)] + list(scores)))
    rows = []
    for rid in ids:
        meta = rules.get(rid, {})
        role = ("Ведущее правило" if rid == config.get("leader") else
                "Подтверждающее правило" if rid == config.get("supporter") else "")
        data = scores.get(rid)
        if isinstance(data, dict):
            available, matched, score = data.get("available"), data.get("matched"), data.get("score")
            status = "Недоступно" if available is False else "Сработало" if matched is True else "Не сработало" if matched is False else "Нет данных"
        else:
            score = data
            status = "Нет оценки" if data is None else "Оценено"
        thresholds = []
        if priority and rid == config.get("leader"):
            thresholds = [("Нижний", score_text(config.get("lower"))), ("Верхний", score_text(config.get("upper")))]
        elif priority and rid == config.get("supporter"):
            thresholds = [("Порог", score_text(config.get("support_threshold")))]
            if combo.get("reason") == "leading_above_upper":
                status = "Подтверждение не требуется" if data is not None else "Не требуется / нет оценки"
        rows.append({"id": rid, "title": meta.get("title") or role or "Правило (название не сохранено)",
                     "role": role, "method": method_label(meta.get("kind")) if meta.get("kind") else "",
                     "score": score_text(score), "status": status, "thresholds": thresholds})
    return {"mode": MODES.get(combo.get("mode"), "Комбинация правил"),
            "reason": REASONS.get(combo.get("reason"), "Причина не расшифрована; см. технические данные."),
            "rows": rows}


def exact_excerpt_parts(finding):
    """Mark only the stored literal span, never a speculative ML attribution."""
    excerpt = finding.get("excerpt") or ""
    if finding.get('threat_spans') and finding.get('span_source_text') == excerpt:
        return span_parts(excerpt, finding['threat_spans'])
    if finding.get("source") in CONTEXTUAL:
        if not excerpt:
            candidates = [part for part in finding.get("fragments") or []
                          if isinstance(part.get("excerpt"), str) and part["excerpt"]
                          and type(part.get("score")) in (int, float)
                          and math.isfinite(part["score"])]
            if candidates:
                excerpt = max(candidates, key=lambda part: part["score"])["excerpt"]
        return [{"text": excerpt, "marked": False}] if isinstance(excerpt, str) and excerpt else []
    if not isinstance(excerpt, str) or not excerpt:
        return []
    literal = finding.get("original_excerpt")
    if isinstance(literal, str) and literal and excerpt.count(literal) == 1:
        start = excerpt.index(literal)
        return [{"text": excerpt[:start], "marked": False},
                {"text": literal, "marked": True},
                {"text": excerpt[start + len(literal):], "marked": False}]
    start, end = finding.get("start"), finding.get("end")
    if type(start) is int and type(end) is int and end > start and end - start == len(excerpt):
        return [{"text": excerpt, "marked": True}]
    return [{"text": excerpt, "marked": False}]


def highlighted_body(text, analysis):
    """Verify source, coordinates and literal against displayed current text."""
    if not isinstance(text, str) or not text:
        return []
    limit = (analysis or {}).get("semantic_body_length")
    if type(limit) is not int or not 0 <= limit <= len(text):
        limit = len(text)
    ranges = []
    for finding in ((analysis or {}).get("findings") or [])[:2000]:
        if finding.get('document_id') == 'body':
            for span in finding.get('original_threat_spans', []):
                a, b = span.get('start'), span.get('end')
                if type(a) is int and type(b) is int and 0 <= a < b <= limit and span.get('text') == text[a:b]:
                    ranges.append((a, b))
        if finding.get('document_id') == 'body' and finding.get('span_source_text') == text:
            for span in finding.get('threat_spans', []):
                start, end = span.get('start'), span.get('end')
                if (type(start) is int and type(end) is int and 0 <= start < end <= limit
                        and span.get('text') == text[start:end]):
                    ranges.append((start, end))
        if finding.get("document_id") != "body" or finding.get("source") in CONTEXTUAL or finding.get('coordinate_source') == 'prepared_text':
            continue
        start, end = finding.get("start"), finding.get("end")
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= limit:
            continue
        literal = finding.get("original_excerpt") or finding.get("excerpt")
        if isinstance(literal, str) and literal == text[start:end]:
            ranges.append((start, end))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    result, offset = [], 0
    for start, end in merged:
        result.extend([{"text": text[offset:start], "marked": False}, {"text": text[start:end], "marked": True}])
        offset = end
    result.append({"text": text[offset:], "marked": False})
    return result


def span_parts(text, spans):
    """Python Unicode slicing; template autoescaping is deliberately preserved."""
    parts, cursor = [], 0
    for span in spans:
        start, end = span.get('start'), span.get('end')
        if (type(start) is not int or type(end) is not int or not cursor <= start < end <= len(text)
                or span.get('text') != text[start:end]):
            continue
        parts.extend([{'text': text[cursor:start], 'marked': False},
                      {'text': text[start:end], 'marked': True}])
        cursor = end
    parts.append({'text': text[cursor:], 'marked': False})
    return parts


def reader_body_parts(text, analysis, has_attachments=False):
    """Render only the actual body; leave combined evidence text untouched."""
    text = text if isinstance(text, str) else ""
    length = (analysis or {}).get("semantic_body_length")
    if type(length) is int and 0 <= length <= len(text):
        text = text[:length]
    elif has_attachments:
        # Legacy records lack a verified boundary: never expose attachment
        # extraction as the body. Reanalysis can restore this metadata.
        return {"preview": [], "rest": [], "boundary_missing": True}
    parts = highlighted_body(text, analysis)
    if len(text) <= 4000:
        return {"preview": parts, "rest": [], "boundary_missing": False}
    # Roughly 30%, with a cap for extremely large letters.
    remaining = min(len(text) * 3 // 10, 6000)
    preview, rest = [], []
    for part in parts:
        value = part["text"]
        if remaining > 0:
            head = value[:remaining]
            if head:
                preview.append({**part, "text": head})
            remaining -= len(head)
            value = value[len(head):]
        if value:
            rest.append({**part, "text": value})
    return {"preview": preview, "rest": rest, "boundary_missing": False}


def prediction_display(analysis):
    categories, rules = configuration_labels(analysis)
    for category in (analysis or {}).get("inference_snapshot", {}).get("categories", []):
        categories.setdefault(category.get("id"), category.get("name"))
    result = []
    for prediction in (analysis or {}).get("ml_predictions", []):
        row = dict(prediction)
        row["category_title"] = categories.get(row.get("category")) or row.get("category") or "Категория не указана"
        row["rule_title"] = rules.get(row.get("rule_id"), {}).get("title") or ("Правило (название не сохранено)" if row.get("rule_id") else "Общая классификация")
        row["engine_title"] = method_label(row.get("engine"))
        row["score_text"] = score_text(row.get("confidence"))
        row["threshold_text"] = score_text(row.get("threshold"))
        row["document_title"] = "Тело письма" if row.get("document_id") == "body" else row.get("filename") or "Документ (см. подробности)"
        result.append(row)
    return result
