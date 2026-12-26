"""Persistence-free deterministic analysis using the original MICE algorithms."""

from types import SimpleNamespace


def analyze(payload):
    from app.advanced_detectors import pii
    from app.categories import annotate_builtin_context
    from app.detectors import VERSION, detect
    from app.document_templates import finding_for_template
    from app.fingerprints import compare
    from app.text_normalizer import DEFAULTS
    from app.evidence import normalized_variant, unique_findings

    text, config = payload["text"], payload["configuration"]
    options = {**DEFAULTS, **config["settings"].get("normalizer", {})}
    from app.detector_catalog import DETECTORS

    enabled = config["settings"].get("detectors", {})
    disabled = {category for key, value in DETECTORS.items() if not enabled.get(key, True) for category in value[2]}
    disabled.update(config.get("inactive_categories", []))
    legacy_disabled = set(disabled)
    if config.get('explicit_native_rules'):
        from app.native_rules import TEXT_CODES
        legacy_disabled.update(TEXT_CODES)
    normalization = {"enabled": bool(options["enabled"] and options.get("apply_keywords", True) and enabled.get("normalizer", True)), "transforms": []}
    # Never combine context from different MIME documents. Older callers without
    # documents retain the single-source API, but the mail pipeline supplies them.
    documents = payload.get("documents", [{"id": "message", "text": text}])
    from app.text_match import CompiledRuleSet, PreparedDocument
    compiled = CompiledRuleSet()
    findings, checks = [], []
    from app.rule_scope import rule_allowed
    from app.check_diagnostics import rule_record
    direction = config.get("mail_direction")
    groups = [
        {"category": SimpleNamespace(**bucket["category"]),
         "rules": [SimpleNamespace(**rule) for rule in bucket["rules"]
                   if rule_allowed(bucket["category"], rule, direction)]}
        for bucket in config["groups"]
    ]
    for document in documents:
        source_text = document["text"]
        normalized = normalized_variant(source_text, options["sensitivity"]) if normalization["enabled"] else None
        if normalized:
            normalization["transforms"] = sorted(set(normalization["transforms"]) | set(normalized[2]))
        local = detect(source_text, disabled=legacy_disabled)
        if enabled.get("pii", True):
            local.extend(pii(source_text, disabled=legacy_disabled))
        prepared = PreparedDocument(source_text)
        start = len(checks)
        annotate_builtin_context(groups, source_text, local, prepared=prepared, compiled=compiled, normalized=normalized,
                                 checks=checks, document_id=document["id"])
        # These buckets are outside the grouped worker in the mail pipeline.
        # Record their actual route, not a fabricated negative match.
        from app.check_diagnostics import rule_record
        from app.rule_groups import grouped
        recorded = {(row["category"], row["rule_id"]) for row in checks[start:]}
        for raw, bucket in zip(config["groups"], groups):
            if grouped(raw):
                continue
            category = bucket["category"]
            for row in raw["rules"]:
                if not rule_allowed(raw["category"], row, direction):
                    checks.append(rule_record(category, SimpleNamespace(**row), document["id"],
                                              "skipped", "mail_direction_excluded"))
            for rule in bucket["rules"]:
                if (category.id, rule.id) not in recorded:
                    checks.append(rule_record(category, rule, document["id"], "skipped", "not_routed"))
        for hit in local:
            hit["document_id"] = document["id"]
            if hit.get("end", 0) > hit.get("start", 0):
                hit.setdefault("original_excerpt", source_text[hit["start"]:hit["end"]])
        findings.extend(local)
    for reference in config["references"]:
        if not enabled.get("reference", True) or "REFERENCE_DOCUMENT" in disabled:
            break
        if (reference["fingerprint"] or {}).get("visual_template"):
            continue
        template = (reference["fingerprint"] or {}).get("document_template")
        if template:
            for attachment in payload["attachments"]:
                if attachment["status"] not in {"ANALYZED", "PARTIAL"} or not attachment["text"].strip():
                    continue
                hit = finding_for_template(attachment["text"], template, reference["id"], attachment["name"])
                if hit:
                    from app.category_catalog import LEGACY_ALIASES
                    hit['category'] = LEGACY_ALIASES.get(hit['category'], hit['category'])
                    hit["document_id"] = attachment.get("id", attachment["name"])
                    hit["reference_id"] = reference["id"]
                    findings.append(hit)
            continue
        for document in documents:
            match = compare(document["text"], reference["text"], reference["fingerprint"])
            if match["exact"] or (match["reference_coverage"] >= 0.3 and len(match["matched_fragments"]) >= 3):
                excerpt = "\n".join(match["matched_fragments"])[:1000]
                findings.append({
                    "category": "REFERENCE_DOCUMENT", "rule_id": reference["id"], "risk": 75,
                    "confidence": match["reference_coverage"], "start": 0, "end": 0, "excerpt": excerpt,
                    "source": "fingerprint", "version": "shingle5-minhash64-v1", "reason": match["reason"],
                    "status": "ANALYZED", "similarity": match, "document_id": document["id"],
                })
    return {
        "findings": unique_findings(f for f in findings if f["category"] not in disabled),
        "version": VERSION, "normalization": normalization,
        # User categories are evaluated by the grouped worker.
        "rule_checks": checks,
        "engine_errors": [{"engine": "builtin_context", "rule_id": row["rule_id"],
                           "document_id": row["document_id"], "error": row["error"]}
                          for row in checks if row["status"] == "error"],
        "skipped_checks": ["ml", "llm"],
    }