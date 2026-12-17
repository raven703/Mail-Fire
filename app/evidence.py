"""Source coordinates, conservative normalization and unique evidence identities."""

import re

from app.category_catalog import LEGACY_ALIASES as ALIASES
from app.text_normalizer import normalized_variant


def normalization_safe_regex(pattern):
    # Identifier, secret and ASCII/code expressions run on original text only.
    # Only literal Cyrillic patterns (without regex operators) are safe here.
    return bool(re.search("[А-Яа-яЁё]", pattern)) and not re.search(r"[^А-Яа-яЁё\s-]", pattern)


def map_finding(hit, original, spans, transforms):
    hit = dict(hit)
    start, end = hit["start"], hit["end"]
    if end <= start or end > len(spans):
        raise ValueError("Invalid normalized evidence coordinates")
    hit["normalized_excerpt"] = hit.get("original_excerpt", hit.get("excerpt", ""))
    hit["start"], hit["end"] = spans[start][0], spans[end-1][1]
    hit["original_excerpt"] = original[hit["start"]:hit["end"]]
    hit["excerpt"] = original[max(0, hit["start"]-40):hit["end"]+40]
    hit["normalization"] = list(transforms)
    return hit


def unique_findings(findings):
    """Merge the same evidence, retaining all rule provenance and highest risk.

    Different categories retain their evidence for ANY/ALL. policy_matches
    counts an exact shared span only once across categories.
    """
    result = []
    indexed = {}
    predictions = {"custom-horizon", "custom-ml", "custom-llm", "supervised-ml"}
    for item in findings:
        hit = dict(item)
        if hit.get("context_matches"):
            hit["context_matches"] = list(hit["context_matches"])
        hit["category"] = ALIASES.get(hit["category"], hit["category"])
        start, end = hit.get("start", 0), hit.get("end", 0)
        if end > start and hit.get('source') not in predictions:
            key = (hit.get("document_id", "message"), hit["category"], start, end)
        else:
            key = (hit.get("document_id", "message"), hit["category"], hit.get("source"),
                   hit.get("rule_id"), hit.get("filename"), hit.get("excerpt"))
            if hit.get('visual'):
                visual = hit['visual']
                key += (visual.get('page_index'), visual.get('part'), tuple(visual.get('box', [])))
            if hit.get("source") in predictions:
                key += (start, end, hit.get("model_id"))
        if key not in indexed:
            if end > start and hit.get('source') not in predictions:
                # Different rules can describe the same minimal evidence with
                # a wider context span. Containment is not an independent hit.
                for prior_key, prior in indexed.items():
                    a, b = prior.get("start", 0), prior.get("end", 0)
                    if (b > a and prior.get('source') not in predictions and prior.get("document_id", "message") == hit.get("document_id", "message")
                            and prior["category"] == hit["category"]
                            and ((a <= start and end <= b) or (start <= a and b <= end))):
                        key = prior_key
                        break
            if key in indexed:
                prior = indexed[key]
            else:
                indexed[key] = hit
                result.append(hit)
                continue
        prior = indexed[key]
        evidence = prior.setdefault("supporting_rules", [
            {k: prior[k] for k in ("rule_id", "risk", 'original_risk', "match_score", "source", "normalization", 'ml_engine', 'model_id', 'confidence', 'historical_rule', 'rule_version', 'risk_source', 'category_risk', 'threshold') if k in prior}
        ])
        detail = {k: hit[k] for k in ("rule_id", "risk", 'original_risk', "match_score", "source", "normalization", 'ml_engine', 'model_id', 'confidence', 'historical_rule', 'rule_version', 'risk_source', 'category_risk', 'threshold') if k in hit}
        if detail not in evidence:
            evidence.append(detail)
        for support in hit.get('supporting_rules', []):
            if support not in evidence:
                evidence.append(dict(support))
        if hit.get("context_matches"):
            contexts = prior.setdefault("context_matches", [])
            for context in hit["context_matches"]:
                if context not in contexts and len(contexts) < 30:
                    contexts.append(context)
        prior["risk"] = max(prior["risk"], hit["risk"])
    uncertain = {row['document_id'] for row in passport_count_details(result) if row['uncertain']}
    for hit in result:
        if hit['category'] == 'RU_PASSPORT' and hit.get('document_id', 'message') in uncertain:
            hit['object_count_uncertain'] = True
            hit['object_count_reason'] = 'Текстовые и визуальные свидетельства не сопоставлены с конкретными объектами.'
    return result


def evidence_count(findings, *, physical=False):
    # ML/Horizon corroborate a category, never an extra occurrence solely
    # because another method detected the same category. Legacy-only counting
    # stays unchanged, including multiple genuine regex occurrences.
    findings = list(findings)
    # Count distinct visual regions, not reference images. Never subtract text
    # occurrences: attachment identity is not proof of the same physical object.
    visual_passports = [f for f in findings if f.get("category") == "RU_PASSPORT"
                        and f.get("source") == "visual-reference"]
    findings = [f for f in findings if not (f.get("category") == "RU_PASSPORT"
                and f.get("source") == "visual-reference")]
    visual_objects = {}
    for hit in visual_passports:
        visual = hit.get('visual', {})
        doc = hit.get('document_id', 'message')
        key = (visual.get('page_index'), visual.get('part'), tuple(visual.get('box', [])))
        if not physical:
            key += (visual.get('method', 'vector'),)
        objects = visual_objects.setdefault(doc, set())
        if key[2] and any(k[0:2] == key[0:2] and k[3:] == key[3:] and k[2] and box_overlap(k[2], key[2]) >= .5 for k in objects):
            continue
        objects.add(key)
    # The classifier does not count individual objects. If the same page also
    # has vector hits, take the larger lower bound, never add both methods.
    classifier_pages = {(h.get("document_id", "message"), h["visual"].get("page_index"), h["visual"].get("part"))
                        for h in visual_passports if h.get("visual", {}).get("method") == "russian_docs"}
    if classifier_pages and physical:
        vector_objects = {}
        for hit in visual_passports:
            visual = hit.get("visual", {})
            if visual.get("method") == "russian_docs":
                continue
            key = (hit.get("document_id", "message"), visual.get("page_index"), visual.get("part"))
            box = tuple(visual.get("box", []))
            objects = vector_objects.setdefault(key, set())
            if box and any(b and box_overlap(b, box) >= .5 for b in objects):
                continue
            objects.add(box)
        visual_count = sum(max(len(vector_objects.get(key, ())), int(key in classifier_pages))
                           for key in set(vector_objects) | classifier_pages)
    else:
        visual_count = sum(len(objects) for objects in visual_objects.values())
    confirmations = {'custom-horizon', 'custom-ml', 'supervised-ml', 'custom-llm'}
    non_horizon = [f for f in findings if f.get('source') not in confirmations]
    covered = {(f.get('document_id', 'message'), f['category']) for f in non_horizon}
    horizon = {(f.get('document_id', 'message'), f['category']) for f in findings if f.get('source') in confirmations} - covered
    findings = non_horizon
    return visual_count + len(horizon) + len({(f.get("document_id", "message"), f["start"], f["end"])
                if f.get("end", 0) > f.get("start", 0) else
                (f.get("document_id", "message"), f["category"], f.get("source"),
                 f.get("rule_id"), f.get("filename"), f.get("excerpt")) for f in findings})


def object_count(findings):
    """Conservative policy count, separate from the number of evidence items.

    Unmatched passport text and visual evidence may describe the same objects.
    Keep the established counting for other categories and single modalities.
    """
    findings = list(findings)
    overlap = sum(row['text_count'] + row['visual_count'] - row['min_objects']
                  for row in passport_count_details(findings))
    return max(0, evidence_count(findings, physical=True) - overlap)


def passport_count_details(findings):
    """Evidence counts are not a claim of exact physical-object cardinality."""
    documents = {}
    for hit in findings:
        if hit.get('category') == 'RU_PASSPORT':
            documents.setdefault(hit.get('document_id', 'message'), []).append(hit)
    result = []
    for doc, rows in documents.items():
        visual = [h for h in rows if h.get('source') == 'visual-reference']
        text = [h for h in rows if h.get('source') not in {
            'visual-reference', 'custom-horizon', 'custom-ml', 'supervised-ml', 'custom-llm'}]
        if not visual or not text:
            continue
        a, b = evidence_count(text), evidence_count(visual, physical=True)
        result.append({'document_id': doc, 'uncertain': True, 'text_count': a, 'visual_count': b,
                       'min_objects': max(a, b), 'max_objects': a + b,
                       'reason': 'Нет достоверного сопоставления текстовых и визуальных объектов; свидетельства считаются раздельно.'})
    return result


def box_overlap(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - intersection
    return intersection / union if union > 0 else 0