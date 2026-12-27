"""Grouped detection on the neural worker, with optional LLM adjudication."""
from records.result_cache import tracked
import hashlib
from functools import partial
from pathlib import PurePath
from time import monotonic
from types import SimpleNamespace

from django.db import transaction

from app.categories import _hits, _make_finding
from app.attachment_sampling import model_window_limit, select_indexes
from app.check_diagnostics import SCOPE_REASONS, ocr_coverage_lost, rule_record, unavailable
from app.ml_bindings import model_hashes
from app.horizon import analyze_document, chunks, score_pairs
from app.ocr_evidence import filter_ocr_text
from app.rule_groups import effective_groups, grouped
from app.rule_scope import omission, rule_allowed
from app.semantic_text import prepare
from app.table_text import project, SKIP
from app.normalizer_pipeline import normalized_input, apply_input_exclusions, exclude_evidence, source_window
from pipeline.evidence import same_generation
from pipeline.inference import enabled
from pipeline.parser_client import call
from pipeline.parser_errors import ParserError, ParserUnavailable
from pipeline.semantic_detection import documents
from pipeline.services import enqueue, finish, locked_current
from pipeline.trial_progress import observed_call, observed_result, observed_scope, trial_execution
from records.models import Category, CategoryRule, Content, Message, MLModel

OFFICE_EXTENSIONS = {".xls", ".xlsx", ".xlsm", ".csv", ".doc", ".docx", ".odt"}
MAX_TEXT = 250_000
MAX_WINDOWS = 24
MAX_DISPUTES = 8
OFFICE_MIN_CHARS = 4000
OFFICE_FALLBACK_WINDOWS = 2
EXACT = {"keywords", "regex", "reference", "native", "visual", "semantic"}


def rule_enabled(rule, flags, settings):
    if rule.kind == 'native':
        from app.native_rules import enabled as native_enabled
        return native_enabled(rule.config['detector'], flags)
    if rule.kind == 'visual':
        return flags.get('visual', True) and flags.get('reference', True) and settings.get('visual_detection', {}).get('enabled', True)
    return flags.get(rule.kind, True)


def rule_applicable(rule, identifier, filename):
    # Macro scanning is a binary Office check, never a text/PDF check.
    if rule.kind == 'native' and rule.config.get('detector') == 'OFFICE_MACRO':
        return identifier not in {'body', 'subject'} and PurePath(filename.lower()).suffix in {
            '.doc', '.docx', '.docm', '.dotm', '.xls', '.xlsx', '.xlsm', '.xlsb',
            '.ppt', '.pptx', '.pptm', '.potm', '.odt', '.ods', '.odp', '.zip', '.eml', '.msg'}
    if rule.kind == 'visual':
        from app.visual_pages import supported
        return identifier not in {'body', 'subject'} and supported(filename, '')
    return True


def context_related(primary, supporting, config):
    scope = config.get('context_scope', 'attachment')
    if scope == 'message':
        return True
    if primary.get('document_id') != supporting.get('document_id'):
        return False
    if scope == 'attachment':
        return True
    if scope == 'page':
        a = primary.get('visual', {}).get('page_index', primary.get('page_index'))
        b = supporting.get('visual', {}).get('page_index', supporting.get('page_index'))
        return a is not None and b is not None and a == b
    # Text offsets only; never infer OCR boxes or map text onto visual regions.
    if primary.get('visual') or supporting.get('visual'):
        return False
    a, b = primary.get('start', 0), primary.get('end', 0)
    c, d = supporting.get('start', 0), supporting.get('end', 0)
    if b <= a or d <= c:
        return False
    distance = 0 if scope == 'fragment' else config.get('context_distance', 500)
    if scope == 'fragment':
        return max(a, c) < min(b, d)
    return a <= d + distance and c <= b + distance


def apply_context_roles(findings, context_hits, config):
    by_category = {b['category']['id']: b for b in config['groups']}
    output = []
    for hit in findings:
        bucket = by_category.get(hit['category'])
        if bucket is None:
            continue
        roles = [r for r in bucket['rules'] if r['config'].get('evidence_role') in ('context', 'confirmation', 'required')]
        attached = []
        accepted = True
        for rule in roles:
            matches = [h for h in context_hits.get(rule['id'], []) if context_related(hit, h, rule['config'])]
            if rule['config'].get('evidence_role') in ('required', 'confirmation') and not matches:
                accepted = False
            attached.extend(matches)
        if accepted:
            if attached:
                hit = {**hit, 'context_matches': attached}
            output.append(hit)
    return output


def priority_result(group, scores):
    if group.get('legacy_priority'):
        from app.detector_combination import decide
        matched, _ = decide(scores, group)
        return 'confirmed' if matched else 'incomplete' if scores.get(group['leader']) is None else 'negative'
    leader, support = (scores.get(group[key]) for key in ("leader", "supporter"))
    if leader is not None and support is not None and leader >= group["lower"] and support >= group["support_threshold"]:
        return "confirmed"
    if (leader is not None and leader >= group["lower"]) or (support is not None and support >= group["support_threshold"]):
        if group["llm"] and leader is not None and support is not None:
            return "disputed"
        strong = (leader is not None and leader >= group["upper"]) or (
            support is not None and support >= group["support_threshold"])
        if (leader is None or support is None) and (group["llm"] or not strong):
            return "review"
        return group["strong_action"] if strong else "diagnostic"
    return "incomplete" if leader is None or support is None else "negative"


def worker_kind(config):
    flags = config.get("settings", {}).get("detectors", {})
    return "neural.grouped" if any(
        rule["kind"] in {"ml", "horizon"} and enabled(rule["kind"]) and flags.get(rule["kind"], True)
        for bucket in config["groups"] if grouped(bucket) for rule in bucket["rules"]
        if rule_allowed(bucket["category"], rule, config.get("mail_direction"))
        and (rule["kind"] != "ml" or not config.get("explicit_ml_bindings") or model_hashes(rule["config"]))
    ) else "analysis.grouped"


def ml_models(buckets):
    from app.model_cache import ArtifactRef
    bindings = {sha for bucket in buckets for rule in bucket["rules"] if rule["kind"] == "ml"
                for sha in model_hashes(rule["config"])}
    rows = MLModel.objects.filter(artifact_sha256__in=bindings).defer('artifact').order_by('created_at', 'pk')
    return {row.artifact_sha256: SimpleNamespace(
            id=row.pk, name=row.name, engine=row.engine, metrics=row.metrics, active=row.active,
            eligible=row.eligible, category_id=row.category_id,
            inference_config=row.inference_config,
            artifact=ArtifactRef(row.artifact_sha256, row.artifact_size)) for row in rows}


def local_prediction(rule, text, category, models, settings):
    from app.ml_runtime import infer_models
    from app.ml_compatibility import supports_category
    flags = settings.get("detectors", {})
    if not flags.get(rule.kind, True):
        return unavailable("engine_disabled")
    if rule.kind in {"ml", "horizon"} and not enabled(rule.kind):
        return unavailable("deployment_disabled")
    if rule.kind == "ml" and enabled("ml"):
        config = dict(rule.config)
        if config.get('dual_threshold'):
            config['_context_spans'] = settings.get('_context_spans', ())
        sha = config.get("model_sha256")
        hashes = model_hashes(config)
        if not hashes:
            return {"coverage": "not_applicable", "reason_code": "no_model_binding"}
        if config.get("legacy_ml_inference") or config.get("legacy_model_sha256s"):
            from app.ml_thresholds import effective_threshold
            try:
                bound_models = [SimpleNamespace(**{**vars(model), "active": True})
                                for key, model in models.items() if key in hashes and supports_category(model, category.id)]
            except Exception as exc:
                return unavailable("inference_error", [{"error": type(exc).__name__}])
            if not bound_models:
                if set(hashes) - models.keys():
                    return unavailable("model_not_found")
                return {"coverage": "not_applicable", "reason_code": "no_model_binding"}
            predictions, errors = infer_models(bound_models, text, subject=settings.get("_subject", ""),
                **({"attachment": True, "attachment_identity": settings.get("_attachment_identity")}
                   if settings.get("_attachment") else {}))
            resolved = []
            for prediction in predictions:
                if prediction["category"] == category.id:
                    threshold, source = effective_threshold(config, prediction)
                    resolved.append({**prediction, "threshold": threshold, "threshold_source": source})
            # A matching model cannot be hidden by another model's higher raw
            # score but higher individual threshold.
            return max(resolved, key=lambda p: (p["confidence"] >= p["threshold"], p["confidence"]), default=unavailable("inference_error" if errors else "category_not_in_model", errors))
        model = models.get(sha)
        if model is None:
            return unavailable("model_not_found")
        if model.category_id not in (None, category.id):
            return unavailable("model_category_mismatch")
        try:
            if not supports_category(model, category.id):
                return unavailable('model_category_mismatch')
        except Exception as exc:
            return unavailable('inference_error', [{'error': type(exc).__name__}])
        if model and model.category_id in (None, category.id):
            if model.engine in {"rubert", "setfit"} and "context" not in config and settings.get("_group_scope") != "document":
                config["context"] = {"text_mode": "windows", "context_size": 512, "overlap": .25}
            model = SimpleNamespace(**{**vars(model), "active": False})
            predictions, errors = infer_models([model], text, rules=[{**vars(rule), "config": config}], subject=settings.get("_subject", ""),
                **({"attachment": True, "sample_limit": settings.get("_sample_limit", 0) if not config.get("dual_threshold") else 0,
                    "priority_spans": settings.get("_context_spans", ()),
                    "attachment_identity": settings.get("_attachment_identity")} if settings.get("_attachment") else {}))
            if config.get('dual_threshold') and errors:
                return unavailable("inference_error", errors)
            selected = next((p for p in predictions if p.get("category") == category.id
                             and p.get("rule_id") == rule.id), None)
            return selected if selected is not None else unavailable(
                "inference_error" if errors else "category_not_in_model", errors)
    if rule.kind == "horizon" and enabled("horizon"):
        horizon = settings.get("horizon_detection", {})
        backend = horizon.get("backend", "pytorch")
        kwargs = {"device": horizon.get("device", "cpu")}
        if backend != "pytorch":
            from app.horizon import fingerprint
            validation = horizon.get("onnx_validation", {})
            kwargs.update(backend=backend, validation=validation)
        predictions, errors = analyze_document(text, [rule], scorer=partial(score_pairs, **kwargs))
        if rule.id in predictions:
            predictions[rule.id]["inference_backend"] = backend
        if not errors and rule.id in predictions:
            return predictions[rule.id]
        return unavailable('inference_error' if errors else 'no_score', errors)
    return unavailable('no_score')


def regex_spans(text, pattern):
    return call("regex", text.encode(), pattern)["spans"]


def restore_ml_bindings(config):
    if config.get("explicit_ml_bindings"):
        return config
    pending = {r["id"] for b in config["groups"] for r in b["rules"]
               if r["kind"] == "ml" and not model_hashes(r["config"])}
    if not pending:
        return config
    saved = dict(CategoryRule.all_objects.filter(pk__in=pending).values_list("pk", "config"))
    bindings = {key: {k: v for k, v in options.items()
                      if k in {"model_sha256", "legacy_ml_inference", "legacy_model_sha256s"}}
                for key, options in saved.items()
                if options.get("legacy_ml_inference") or options.get("legacy_model_sha256s")}
    return {**config, "groups": [{**b, "rules": [
        {**r, "config": {**r["config"], **bindings[r["id"]]}} if r["id"] in bindings else r
        for r in b["rules"]]} for b in config["groups"]]}


def analyze(parts, config, references=()):
    from app.evidence import map_finding, normalization_safe_regex, normalized_variant
    from app.text_match import CompiledRuleSet, PreparedDocument, excluded
    started = monotonic()
    buckets = [bucket for bucket in config["groups"] if grouped(bucket)]
    direction = config.get("mail_direction")
    models = ml_models([{**b, "rules": [r for r in b["rules"]
                       if rule_allowed(b["category"], r, direction)]} for b in buckets])
    findings, trace, disputes, rule_checks = [], [], [], []
    settings = config["settings"]
    subject = prepare(next((text for identifier, _, text in parts if identifier == "subject"), ""))
    flags = settings.get("detectors", {})
    compiled = CompiledRuleSet()
    context_hits = {}
    budgets = {b['category']['id']: MAX_WINDOWS for b in buckets}
    for identifier, filename, original in sorted(parts, key=lambda p: {"subject": 0, "body": 1}.get(p[0], 2)):
        attachment = identifier not in {"subject", "body"}
        sample_limit = model_window_limit() if attachment else 0
        with observed_scope(filename or identifier, "document"):
            semantic_inputs = {}
            normalized_inputs = {}
            rule_inputs = {}
            native_cache = {'_internal_domains': config.get('internal_domains', [])}
            normalized_subject = None
            normalizer = settings.get("normalizer", {})
            local_refs = [{**hit, "reference_id": hit.get("reference_id", hit.get("rule_id"))} for hit in references
                          if hit.get("document_id") == identifier and not hit.get('detection_group')]
            for bucket in buckets:
                with observed_scope(bucket["category"]["name"], "category"):
                    text = original
                    category = SimpleNamespace(**bucket["category"])
                    rules = {row["id"]: SimpleNamespace(**row) for row in bucket["rules"]}
                    groups = effective_groups(bucket["category"], bucket["rules"])
                    omissions = {r["id"]: reason for r in bucket["rules"]
                                 if (reason := omission(bucket["category"], r, direction, identifier, original))}
                    rule_checks.extend(rule_record(category, rules[key], identifier, "skipped", reason)
                                       for key, reason in omissions.items())
                    if not any(key in rules and key not in omissions for g in groups for key in g["rules"]):
                        continue
                    if identifier == "subject":
                        excluded_ids = {key for group in groups if group.get("scope") == "document" for key in group["rules"]}
                        rule_checks.extend(rule_record(category, rules[key], identifier, "skipped", "subject_outside_scope")
                                           for key in sorted(excluded_ids) if key in rules and key not in omissions)
                        groups = [group for group in groups if group.get("scope") != "document"]
                        if not groups:
                            continue
                    # New stage groups share the same OCR and window strategy.
                    # Migrated document-scope groups retain their full-document inputs.
                    windowed = any(g.get("scope") != "document" for g in groups)
                    ocr = None
                    if windowed and not any(g.get("scope") == "document" for g in groups):
                        # Match OCR against the full extracted text before applying the
                        # normal input cap; preserve native text and original offsets.
                        filtered, ocr = filter_ocr_text(original, config.get("attachment_ocr", {}).get(identifier, {}), filename)
                        text = filtered
                        if not text.strip() and not local_refs:
                            reason = (ocr["reason"] or "no_text") if ocr else "no_text"
                            if ocr and ocr_coverage_lost(ocr):
                                reason = "ocr_quality_coverage"
                            incomplete = reason not in {"no_text", "ocr_empty"}
                            rule_checks.extend(rule_record(category, rule, identifier,
                                "incomplete" if incomplete else "not_applicable", reason) for rule in rules.values() if rule.id not in omissions)
                            if ocr:
                                trace.append({"category": category.id, "category_name": category.name,
                                    "group": "Нейросетевое обнаружение", "role": "neural",
                                    "document_id": identifier, "document": filename or "Письмо",
                                    "coverage": "incomplete" if incomplete else "full",
                                    "ocr": ocr, "chars": len(original), "windows": [],
                                    "windows_total": 0, "windows_selected": 0})
                            continue
                    elif not text.strip() and not local_refs:
                        rule_checks.extend(rule_record(category, rule, identifier, "skipped", "no_text")
                                           for rule in rules.values() if rule.id not in omissions)
                        continue
                    prepared = PreparedDocument(text)
                    variant = normalized_variant(text, normalizer.get("sensitivity", "medium")) if (
                        normalizer.get("enabled") and normalizer.get("apply_keywords", True) and flags.get("normalizer", True)) else None
                    variant_prepared = PreparedDocument(variant[0]) if variant else None
                    exact, exact_times, exact_errors = {}, {}, {}
                    for rule in rules.values():
                        if rule.id in omissions or rule.kind not in EXACT or not rule_enabled(rule, flags, settings) or not rule_applicable(rule, identifier, filename):
                            continue
                        tick = monotonic()
                        try:
                            hits = observed_call(rule.title, rule.kind, _hits, rule, category, text, local_refs, {}, prepared=prepared, compiled=compiled, regex_search=regex_spans, native_cache=native_cache)
                            if variant and (rule.kind == "keywords" or rule.kind == "regex" and normalization_safe_regex(rule.config.get("pattern", ""))):
                                for hit in _hits(rule, category, variant[0], local_refs, {}, prepared=variant_prepared, compiled=compiled, regex_search=regex_spans):
                                    mapped = map_finding(hit, text, variant[1], variant[2])
                                    if not excluded(text, mapped["start"], mapped["end"], rule.config.get("exclude_phrases", [])):
                                        hits.append(mapped)
                        except ParserUnavailable:
                            # Temporary parser pressure must defer the stage, not finalize a rule error.
                            raise
                        except ParserError as exc:
                            exact_errors[rule.id] = exc.reason
                            continue
                        exact[rule.id] = hits
                        if rule.config.get('evidence_role') in ('context', 'confirmation', 'required'):
                            context_hits.setdefault(rule.id, []).extend({**h, 'document_id': identifier} for h in hits)
                        exact_times[rule.id] = round((monotonic() - tick) * 1000, 2)
                    office = windowed and len(text) > OFFICE_MIN_CHARS and PurePath(filename.lower()).suffix in OFFICE_EXTENSIONS
                    candidates = dict(chunks(text[:MAX_TEXT])) if windowed else {}
                    candidates = {start: fragment for start, fragment in candidates.items() if fragment.strip()}
                    total_windows = len(candidates)
                    if windowed:
                        hits = [hit for rows in exact.values() for hit in rows]
                        marked = {start: fragment for start, fragment in candidates.items() if any(
                            hit["start"] < start + len(fragment) and hit["end"] > start for hit in hits)}
                        if office and total_windows > OFFICE_FALLBACK_WINDOWS:
                            if marked:
                                candidates = marked
                            else:
                                # Two deterministic sample windows, even without keywords.
                                starts = list(candidates)
                                candidates = {start: candidates[start] for start in (starts[0], starts[-1])}
                        else:
                            candidates = {**marked, **candidates}
                    predictions, prediction_times = {}, {}
                    for group in groups:
                        with observed_scope(group["title"], "group", role=group.get("role", ""),
                                            leader=group.get('leader'), supporter=group.get('supporter')):
                            members = [rules[key] for key in group["rules"] if key in rules]
                            members = [r for r in members if r.config.get('evidence_role', 'detection') == 'detection'
                                       or r.kind not in EXACT]
                            if not members:
                                continue
                            active_members = [r for r in members if r.id not in omissions]
                            if not active_members:
                                continue
                            # Local rules retain exact original coordinates; semantic
                            # groups use one prepared view BEFORE chunks and limits.
                            semantic_group = any(r.kind in {"ml", "horizon", "llm"} for r in active_members)
                            raw_text = filtered if windowed and not any(g.get("scope") == "document" for g in groups) else original
                            skip_table = False
                            if semantic_group:
                                if raw_text not in semantic_inputs:
                                    with observed_scope('Подготовка содержательного текста', 'text_preparation'):
                                        semantic_inputs[raw_text] = project(raw_text, filename, config.get('attachment_ocr', {}).get(identifier), representations=config.get('body_representations', ()) if identifier == 'body' else ())
                                text = semantic_inputs[raw_text]
                                skip_table = text.stats.get('skip_reason') == SKIP
                                if skip_table:
                                    rule_checks.extend(rule_record(category, r, identifier, "skipped", SKIP)
                                                       for r in active_members if r.kind in {"ml", "horizon", "llm"})
                                    if all(r.kind in {"ml", "horizon", "llm"} for r in active_members):
                                        continue
                                base_semantic_text = text
                                if not skip_table and any(r.kind in {"ml", "horizon"} and enabled(r.kind) and flags.get(r.kind, True) for r in active_members):
                                    if raw_text not in normalized_inputs:
                                        normalized_inputs[raw_text] = normalized_input(
                                            text, normalizer if flags.get("normalizer", True) else {})
                                    text = normalized_inputs[raw_text]
                                office = windowed and len(text) > OFFICE_MIN_CHARS and PurePath(filename.lower()).suffix in OFFICE_EXTENSIONS
                                candidates = dict(chunks(text[:MAX_TEXT])) if windowed else {}
                                candidates = {a: f for a, f in candidates.items() if f.strip()}
                                total_windows = len(candidates)
                            else:
                                text = raw_text
                                candidates = dict(chunks(text[:MAX_TEXT])) if windowed else {}
                                candidates = {a: f for a, f in candidates.items() if f.strip()}
                                total_windows = len(candidates)
                            if windowed and office and total_windows > OFFICE_FALLBACK_WINDOWS and not sample_limit:
                                def intersects(fragment_start, fragment, hit):
                                    if not semantic_group:
                                        return hit['start'] < fragment_start + len(fragment) and hit['end'] > fragment_start
                                    return any(hit['start'] < b and hit['end'] > a
                                               for point in text.offsets[fragment_start:fragment_start + len(fragment)]
                                               if point is not None for a, b in [point])
                                marked = {a: f for a, f in candidates.items() if any(
                                    intersects(a, f, hit) for hits in exact.values() for hit in hits)}
                                starts = list(candidates)
                                candidates = marked or {a: candidates[a] for a in (starts[0], starts[-1])}
                            # Explicit exact detection is independent of the neural/group
                            # decision, but still goes through the normal policy engine.
                            for rule in members:
                                if rule.kind in EXACT - {'visual'} and rule.config.get("independent_detection") is True and not rule.config.get("builtin_context") and rule.config.get('evidence_role', 'detection') == 'detection':
                                    findings.extend({**hit, "document_id": identifier, "filename": filename,
                                                     "detection_group": group["title"], "confirmation": "independent"}
                                                    for hit in exact.get(rule.id, []))
                            context_only = group.get("role") == "context" and group.get("context_only", True)
                            whole = group.get("scope") == "document"
                            # The shared-encoder artifact owns its token windows. A group
                            # containing it must compare document-level detector scores,
                            # not re-score the complete document for each external window.
                            whole |= any(r.kind == 'ml' and not r.config.get('legacy_ml_inference') and getattr(models.get(r.config.get('model_sha256')),
                                         'engine', '') == 'rubert-multitask' for r in active_members)
                            if group.get("legacy_priority") and not context_only:
                                # Historical priority ignored rules outside the selected pair.
                                rule_checks.extend(rule_record(category, r, identifier, "skipped", "legacy_priority_unused")
                                                   for r in members if r.id not in {group.get("leader"), group.get("supporter")})
                                members = [r for r in members if r.id in {group.get("leader"), group.get("supporter")}]
                                active_members = [r for r in members if r.id not in omissions]
                                if members and not active_members:
                                    continue
                                if not members:
                                    trace.append({"category": category.id, "group": group["title"], "role": group.get("role"),
                                                  "document_id": identifier, "coverage": "incomplete", "reason_code": "invalid_priority", "windows": [{"state": "review"}]})
                                    continue
                            if not context_only and not group.get("legacy_priority") and group["mode"] == "priority" and (
                                    len(members) != 2 or {r.id for r in members} != {group.get("leader"), group.get("supporter")}):
                                trace.append({"category": category.id, "group": group["title"], "role": group.get("role"), "mode": group["mode"], "document_id": identifier,
                                    "document": filename or "Письмо", "coverage": "incomplete", "reason_code": "invalid_priority", "windows": [{"state": "review"}]})
                                continue
                            budget = budgets[category.id]
                            exact_only = all(rule.kind in EXACT for rule in active_members)
                            spans = [(0, text)] if exact_only or whole else list(candidates.items())
                            model_sampled = False
                            if sample_limit and semantic_group and not exact_only and not whole:
                                # Keep exact-rule scans independent of the model sample.
                                # Select full, contiguous original/prepared windows, with
                                # keyword/regex evidence given priority.
                                marks = [(h["start"], h["end"]) for hits in exact.values() for h in hits]
                                spans = sorted(spans)
                                priority = []
                                for index, (start, fragment) in enumerate(spans):
                                    points = [p for p in text.offsets[start:start + len(fragment)] if p is not None]
                                    if points and any(a < points[-1][1] and b > points[0][0] for a, b in marks):
                                        priority.append(index)
                                limit = min(sample_limit, OFFICE_FALLBACK_WINDOWS) if office and not priority else sample_limit
                                selected = select_indexes(len(spans), limit, priority)
                                model_sampled = len(selected) < len(spans)
                                spans = [spans[index] for index in selected]
                            # Preparation may legitimately remove all substantive text.
                            if semantic_group and not spans and not text.strip():
                                spans = [(0, text)]
                                total_windows = 1
                            other_incomplete = (
                                not exact_only and not whole and (len(text) > MAX_TEXT or len(spans) > budget))
                            ocr_limited = ocr_coverage_lost(ocr or {})
                            coverage = "incomplete" if other_incomplete or ocr_limited or (
                                ocr and ocr["reason"] not in {"", "ocr_empty", "ocr_low_confidence"}) else (
                                "targeted" if office and not exact_only and not whole and len(spans) < total_windows else "full")
                            step = {"category": category.id, "category_name": category.name, "group": group["title"],
                                    "document_id": identifier, "document": filename or ("Тема" if identifier == "subject" else "Тело письма"),
                                    "coverage": coverage, "chars": len(original), "windows": [],
                                    "role": group.get("role") or ("exact" if exact_only else "neural"), "mode": group["mode"],
                                    "windows_total": len(spans) if exact_only or whole else total_windows,
                                    "windows_selected": len(spans) if exact_only or whole else min(len(spans), budget)}
                            if model_sampled:
                                step.update(coverage="incomplete", reason_code="attachment_sampling")
                            if not exact_only and not whole and len(text) > MAX_TEXT:
                                step["reason_code"] = "document_limit"
                            elif not exact_only and not whole and len(spans) > budget:
                                step["reason_code"] = "window_limit"
                            if (step.get("reason_code") in {"document_limit", "window_limit"}
                                    and text.strip() and step["windows_selected"] > 0):
                                step["scope_limited"] = True
                            if ocr:
                                step["ocr"] = ocr
                                if ((not other_incomplete or step.get("scope_limited"))
                                        and text.strip() and ocr_limited and ocr["accepted"] > 0):
                                    step["ocr_quality_limited"] = True
                            if semantic_group:
                                if text.stats.get("normalization", {}).get("rut5", {}).get("error"):
                                    step["coverage"] = "incomplete"
                                    step.pop("ocr_quality_limited", None)
                                    step.pop("scope_limited", None)
                                    step["reason_code"] = "rut5_normalization_unavailable"
                                step['text_preparation'] = text.stats
                                step['coordinate_source'] = 'prepared_text'
                            trace.append(step)
                            selected_spans = spans if exact_only or whole else spans[:budget]
                            if not exact_only and not whole and not context_only and group["mode"] == "any":
                                for rule in members:
                                    findings.extend({**hit, "document_id": identifier, "filename": filename,
                                                     "detection_group": group["title"], "confirmation": "detected"}
                                                    for hit in exact.get(rule.id, []) if rule.config.get('evidence_role', 'detection') == 'detection' and not any(
                                                        hit["start"] < start + len(fragment) and hit["end"] > start
                                                        for start, fragment in selected_spans))
                            if not exact_only and not whole:
                                budgets[category.id] -= len(selected_spans)
                            if not exact_only and len(selected_spans) < len(spans):
                                step["windows"].append({"state": "review"})
                            for start, fragment in selected_spans:
                                end = start + len(fragment)
                                scores, evidence, thresholds, details = {}, {}, {}, {}
                                for rule in members:
                                    if rule.id in omissions:
                                        details[rule.id] = {"check_status": "skipped", "reason_code": omissions[rule.id],
                                                            "optional_omission": True}
                                        continue
                                    if (skip_table
                                            and rule.kind in {"ml", "horizon", "llm"}):
                                        details[rule.id] = {"check_status": "skipped", "reason_code": SKIP, "optional_omission": True}
                                        continue
                                    if not rule_applicable(rule, identifier, filename):
                                        details[rule.id] = {'check_status': 'not_applicable', 'reason_code': 'content_not_applicable'}
                                        continue
                                    if not rule_enabled(rule, flags, settings):
                                        details[rule.id] = {'check_status': 'disabled', 'reason_code': 'engine_disabled'}
                                        continue
                                    if rule.id in exact:
                                        hits = exact[rule.id] if exact_only or whole or skip_table else [hit for hit in exact[rule.id]
                                            if rule.kind in {"reference", 'visual', 'semantic'} or (hit["start"] < end and hit["end"] > start)]
                                        if semantic_group and not whole and not skip_table:
                                            ranges = [point for point in text.offsets[start:end] if point is not None]
                                            hits = [h for h in exact[rule.id] if rule.kind in {'reference', 'visual', 'semantic'} or
                                                    any(h['start'] < b and h['end'] > a for a, b in ranges)]
                                        scores[rule.id], thresholds[rule.id] = (max((h.get("confidence") if h.get("confidence") is not None else 1. for h in hits), default=0.) if group.get("legacy_priority") else float(bool(hits))), 1
                                        evidence[rule.id] = hits[:1] if group.get("legacy_priority") else hits
                                        details[rule.id] = {"duration_ms": exact_times[rule.id] if exact_only else None,
                                            "match_count": len(hits), "matches": [{"start": h["start"], "end": h["end"],
                                            "excerpt": h.get("excerpt", "")[:500]} for h in hits[:10]]}
                                    elif rule.kind in EXACT:
                                        details[rule.id] = {"check_status": "error", "reason_code": "exact_error",
                                                            "error": exact_errors.get(rule.id, "no_score")}
                                        step["coverage"] = "incomplete"
                                        step.pop("ocr_quality_limited", None)
                                        step.pop("scope_limited", None)
                                    elif rule.kind in {"ml", "horizon"}:
                                        multitask = rule.kind == 'ml' and not rule.config.get('legacy_ml_inference') and getattr(models.get(rule.config.get('model_sha256')), 'engine', '') == 'rubert-multitask'
                                        model_input = text if multitask else fragment
                                        model_subject = subject if whole else ""
                                        if whole and model_subject:
                                            if normalized_subject is None:
                                                normalized_subject = normalized_input(subject, normalizer if flags.get("normalizer", True) else {})
                                            model_subject = normalized_subject
                                        if rule.kind == "ml":
                                            # Mask full prepared document before slicing: an excluded
                                            # phrase may straddle a candidate-window boundary.
                                            input_key = (rule.id, id(text))
                                            if input_key not in rule_inputs:
                                                rule_inputs[input_key] = apply_input_exclusions(text, rule.config)
                                            masked = rule_inputs[input_key]
                                            model_input = masked if multitask or whole else masked[start:end]
                                            model_subject = apply_input_exclusions(model_subject, rule.config)
                                        key = (rule.id, 0, len(original), True) if multitask else (rule.id, start, end, whole)
                                        if not model_input.strip():
                                            exclusions = model_input.stats.get("ml_exclusions", {})
                                            before_mask = text if multitask or whole else fragment
                                            reason = ("ml_excluded_text" if before_mask.strip() and exclusions.get("count")
                                                      else "no_text")
                                            details[rule.id] = {"check_status": "skipped", "reason_code": reason,
                                                "optional_omission": True, "model_input_text": str(model_input),
                                                "ml_exclusions": exclusions}
                                            continue
                                        if key not in predictions:
                                            context_spans = []
                                            if multitask and (rule.config.get('dual_threshold') or sample_limit):
                                                # Project exact findings onto prepared text; do not invent offsets.
                                                ranges = sorted((h['start'], h['end']) for hits in exact.values() for h in hits)
                                                from bisect import bisect_left, bisect_right
                                                points = [(i, point[0], point[1]) for i, point in enumerate(model_input.offsets)
                                                          if point is not None]
                                                starts = [p[1] for p in points]
                                                ends = [p[2] for p in points]
                                                for a, b in ranges[:100]:
                                                    left, right = bisect_right(ends, a), bisect_left(starts, b)
                                                    if left < right:
                                                        context_spans.append({'start': points[left][0], 'end': points[right - 1][0] + 1})
                                            tick = monotonic()
                                            predictions[key] = observed_call(rule.title, rule.kind, local_prediction, rule, model_input, category, models,
                                                {**settings, "_group_scope": group.get("scope"), "_subject": model_subject,
                                                 "_context_spans": context_spans, "_attachment": attachment,
                                                 "_attachment_identity": config.get("attachment_identity", {}).get(identifier),
                                                 "_sample_limit": sample_limit})
                                            prediction_times[key] = round((monotonic() - tick) * 1000, 2)
                                        prediction = predictions[key]
                                        if prediction and prediction.get('coverage') == 'not_applicable':
                                            details[rule.id] = {'check_status': 'not_applicable',
                                                                'reason_code': prediction['reason_code']}
                                            continue
                                        if rule.kind == "ml":
                                            prediction = exclude_evidence(prediction, model_input, rule.config)
                                        model = models.get(rule.config.get("model_sha256")) if rule.kind == "ml" else None
                                        details[rule.id] = {"duration_ms": prediction_times[key],
                                            "model_input_text": str(model_input),
                                            "ml_exclusions": (prediction or {}).get("ml_exclusions") or model_input.stats.get("ml_exclusions", {}),
                                            "normalization": model_input.stats.get("normalization", {}),
                                            "model": getattr(model, "name", "") if model else ("Horizon" if rule.kind == "horizon" else ""),
                                            "model_sha256": (prediction or {}).get("model_weights_sha256") or
                                                (prediction or {}).get("model_sha256") or rule.config.get("model_sha256", ""),
                                            "model_id": (prediction or {}).get("model_id") or getattr(model, "id", ""),
                                            "engine": getattr(model, "engine", rule.kind)}
                                        if prediction is not None and prediction.get('inference_diagnostics'):
                                            details[rule.id]['inference_diagnostics'] = prediction['inference_diagnostics']
                                        if prediction is not None and prediction.get('dual_threshold'):
                                            details[rule.id]['dual_threshold'] = prediction['dual_threshold']
                                        if prediction is not None and prediction.get("coverage") == "sampled":
                                            step.update(coverage="incomplete", reason_code="attachment_sampling")
                                            step.pop("scope_limited", None)
                                            step.pop("ocr_quality_limited", None)
                                            details[rule.id].update(windows_total=prediction["windows_total"],
                                                windows_selected=prediction["windows_selected"],
                                                coverage="sampled", reason_code="attachment_sampling")
                                            # A sampled negative is unknown, not a clean result.
                                            # Positive evidence remains eligible for policy evaluation.
                                            if prediction["confidence"] < prediction["threshold"]:
                                                details[rule.id]["check_status"] = "incomplete"
                                                continue
                                        if prediction is not None and prediction.get('coverage') == 'incomplete':
                                            reason = prediction.get('reason_code', 'inference_error')
                                            if reason in SCOPE_REASONS:
                                                details[rule.id].update(reason_code=reason, check_status='incomplete')
                                            else:
                                                details[rule.id].update(error=prediction.get('error', 'dual_context_incomplete'),
                                                    reason_code=reason,
                                                    check_status='disabled' if reason == 'deployment_disabled' else 'error')
                                            step["coverage"] = "incomplete"
                                            step.pop("ocr_quality_limited", None)
                                            step.pop("scope_limited", None)
                                            continue
                                        if prediction is not None:
                                            scores[rule.id] = prediction["confidence"]
                                            thresholds[rule.id] = prediction.get("threshold", rule.config.get("threshold", .5))
                                            source = "custom-" + rule.kind
                                            fragment_evidence = prediction.get("fragments", [])
                                            excerpt = prediction.get("excerpt", fragment)
                                            if multitask:
                                                excerpt = model_input
                                            span_evidence = {}
                                            if prediction.get('threat_spans'):
                                                # Local model coordinates address this exact fragment only.
                                                span_evidence = {'threat_spans': prediction['threat_spans'],
                                                                  'span_source_text': str(model_input),
                                                                  'span_coordinate_source': 'prepared_text',
                                                                  'original_threat_spans': model_input.mapped_spans(prediction['threat_spans'])}
                                            if rule.kind == "ml" and whole and not multitask:
                                                excerpt = max(fragment_evidence, key=lambda row: row["score"], default={}).get("excerpt", "")
                                            evidence[rule.id] = [{**_make_finding(category, rule, excerpt, source,
                                                confidence=scores[rule.id]),
                                                "start": prediction.get("start", 0 if whole else start),
                                                "end": prediction.get("end", 0 if whole else end),
                                                "threshold": thresholds[rule.id],
                                                "model_input_text": str(model_input),
                                                "coordinate_source": "prepared_text",
                                                "text_preparation": text.stats,
                                                **span_evidence,
                                                **{k: prediction[k] for k in ("model_id", "model_sha256", "horizon_score",
                                                                             "fragments", "threshold_source", "experimental", "dual_threshold", "confirmed_context") if k in prediction},
                                                **({"ml_engine": prediction.get("engine")} if rule.kind == "ml" else {})}]
                                for rule in members:
                                    if rule.kind == "llm" and rule.id not in details and not fragment.strip():
                                        details[rule.id] = {"check_status": "skipped", "reason_code": "no_text",
                                                            "optional_omission": True}
                                direct = [rule.id for rule in members if rule.kind == "llm" and flags.get("llm", True)
                                          and not details.get(rule.id, {}).get("optional_omission")]
                                for rule in members:
                                    if rule.id in scores:
                                        details.setdefault(rule.id, {})["check_status"] = "matched" if scores[rule.id] >= thresholds[rule.id] else "not_matched"
                                    elif rule.id in direct:
                                        details.setdefault(rule.id, {})["check_status"] = "pending"
                                    elif "check_status" not in details.get(rule.id, {}):
                                        details.setdefault(rule.id, {}).update(check_status="unavailable", reason_code="no_score")
                                # Only optional alternatives can be omitted. ALL,
                                # priority and explicit confirmations still need proof.
                                omitted = {r.id for r in members if
                                    details.get(r.id, {}).get('check_status') in {'disabled', 'not_applicable'}
                                    and group['mode'] == 'any'
                                    and r.config.get('evidence_role') not in {'required', 'confirmation'}
                                    and not model_hashes(r.config)}
                                # Deliberate empty input is a completed omission in every mode.
                                benign = {r.id for r in members if details.get(r.id, {}).get('optional_omission')}
                                omitted |= benign
                                expected = {r.id for r in members} - omitted
                                for key in omitted:
                                    details[key]['optional_omission'] = True
                                matched = {key for key, value in scores.items() if value >= thresholds[key]}
                                for key in matched:
                                    if rules[key].config.get('evidence_role') in ('context', 'confirmation', 'required'):
                                        context_hits.setdefault(key, []).extend({**h, 'document_id': identifier}
                                            for h in evidence.get(key, []))
                                if context_only:
                                    state = "diagnostic" if matched else "negative"
                                elif group["mode"] == "priority":
                                    # A priority group may impose stricter thresholds, never bypass
                                    # the explicit dual-mode confirmation threshold.
                                    group = dict(group)
                                    if rules[group["leader"]].config.get("dual_threshold") and group["leader"] in thresholds:
                                        group["lower"] = max(group["lower"], thresholds[group["leader"]])
                                        group["upper"] = max(group["upper"], group["lower"])
                                    if rules[group["supporter"]].config.get("dual_threshold") and group["supporter"] in thresholds:
                                        group["support_threshold"] = max(group["support_threshold"], thresholds[group["supporter"]])
                                    state = priority_result(group, scores)
                                    matched = {key for key, threshold in ((group["leader"], group["lower"]),
                                               (group["supporter"], group["support_threshold"])) if scores.get(key, -1) >= threshold}
                                    if set(omissions).intersection(r.id for r in members) and set(scores) == expected:
                                        state = "not_applicable"
                                    elif benign and state in {"incomplete", "review"} and set(scores) == expected:
                                        state = "not_applicable"
                                elif matched and (group["mode"] == "any" or len(matched) == len(members)):
                                    state = "detected" if exact_only else "confirmed"
                                else:
                                    state = ("not_applicable" if not expected or (
                                                 benign and group["mode"] == "all" and set(scores) == expected) else
                                             "incomplete" if set(scores) != expected else "negative")
                                if group.get("legacy_priority") and state == "confirmed" and scores.get(group["leader"], -1) >= group["upper"]:
                                    matched = {group["leader"]}
                                if not context_only and ((state == "incomplete" and not direct) or (set(scores) | set(direct)) != expected):
                                    step["coverage"] = "incomplete"
                                    step.pop("ocr_quality_limited", None)
                                    step.pop("scope_limited", None)
                                observed = (next(iter(hit for key in matched for hit in evidence.get(key, [])), None)
                                            if exact_only else None)
                                observation = {"start": observed["start"] if observed else start,
                                               "end": observed["end"] if observed else end, "state": state,
                                               "excerpt": (observed.get("excerpt", "") if observed else fragment[:500])
                                                          if not exact_only or observed else "",
                                               "input_excerpt": fragment[:8000] if not exact_only else "",
                                               "input_excerpt_truncated": not exact_only and len(fragment) > 8000,
                                               "first_line": text.count("\n", 0, start) + 1 if office else None,
                                               "rules": [{"id": rule.id, "title": rule.title or rule.kind, "kind": rule.kind,
                                                          "score": scores.get(rule.id),
                                                          "independent_detection": rule.config.get("independent_detection") is True,
                                                          "threshold": (group["lower"] if rule.id == group.get("leader") else
                                                              group["support_threshold"] if rule.id == group.get("supporter") else
                                                              thresholds.get(rule.id)) if group["mode"] == "priority" else thresholds.get(rule.id),
                                                          "upper": group["upper"] if group["mode"] == "priority" and rule.id == group.get("leader") else None,
                                                          "role": "Ведущий" if group["mode"] == "priority" and rule.id == group.get("leader") else
                                                              "Подтверждающий" if group["mode"] == "priority" and rule.id == group.get("supporter") else "",
                                                          **details.get(rule.id, {})} for rule in members]}
                                step["windows"].append(observation)
                                observed_result(result='Сработал' if state in {'confirmed', 'incident', 'detected'} else
                                                'Не сработал' if state == 'negative' else 'Неопределённый результат')
                                accepted = [{**hit, "document_id": identifier, "filename": filename,
                                             "detection_group": group["title"], "confirmation": state}
                                            for key in matched if rules[key].config.get('evidence_role', 'detection') == 'detection'
                                            for hit in evidence.get(key, [])]
                                # LLM receives original prepared coordinates, not generated RuT5 text.
                                llm_start, llm_end = (source_window(text, base_semantic_text, start, end)
                                    if semantic_group and (direct or state == "disputed") else (start, end))
                                if direct and not context_only and group["mode"] != "any" and set(omissions).intersection(r.id for r in members):
                                    # A configured group exclusion cannot be replaced by an LLM decision.
                                    observation["state"] = "not_applicable"
                                    for direct_rule in observation["rules"]:
                                        if direct_rule["id"] in direct:
                                            direct_rule.update(check_status="skipped", reason_code="group_scope_not_applicable",
                                                               optional_omission=True)
                                elif direct and not context_only:
                                    # Preserve local evidence while the existing LLM worker scores direct rules.
                                    if group["mode"] == "any" and accepted:
                                        findings.extend(accepted)
                                    if sum(bool(item.get("direct")) for item in disputes) < MAX_WINDOWS:
                                        observation["state"] = "disputed"
                                        disputes.append({"category": category.id, "group": {**group, "rules": [r.id for r in members]}, "document_id": identifier,
                                            "start": start, "end": end, "llm_start": llm_start, "llm_end": llm_end, "hits": accepted, "trace": [len(trace)-1, len(step["windows"])-1],
                                            "direct": direct, "scores": scores, "thresholds": thresholds, "evidence": evidence,
                                            "benign_omissions": sorted(benign),
                                            "filename": filename})
                                    else:
                                        observation["state"] = "review"
                                        step["coverage"] = "incomplete"
                                        step.pop("ocr_quality_limited", None)
                                        step.pop("scope_limited", None)
                                elif state in {"confirmed", "incident", "detected"}:
                                    findings.extend(accepted)
                                elif state == "disputed":
                                    if len(disputes) < MAX_WINDOWS * max(1, len(buckets)):
                                        disputes.append({"category": category.id, "group": group, "document_id": identifier,
                                            "start": start, "end": end, "llm_start": llm_start, "llm_end": llm_end, "hits": accepted, "trace": [len(trace)-1, len(step["windows"])-1],
                                            "strong": scores.get(group["leader"], -1) >= group["upper"]})
                                    else:
                                        observation["state"] = "review"
    decided = {hit["category"] for hit in findings if hit.get("confirmation") != "independent"}
    pending = []
    arbitration = sorted((item for item in disputes if not item.get("direct") and item["category"] not in decided),
                         key=lambda item: not item["strong"])
    allowed = {tuple(item["trace"]) for item in arbitration[:MAX_DISPUTES]}
    for dispute in disputes:
        a, b = dispute["trace"]
        step = trace[a]
        if dispute.get("direct"):
            pending.append(dispute)
        elif dispute["category"] in decided:
            step["windows"][b]["state"] = "diagnostic"
        elif tuple(dispute["trace"]) not in allowed:
            step["coverage"] = "incomplete"
            step.pop("ocr_quality_limited", None)
            step.pop("scope_limited", None)
            step["windows"][b]["state"] = "review"
    pending.extend(item for item in arbitration[:MAX_DISPUTES] if item["category"] not in decided)
    findings = apply_context_roles(findings, context_hits, config)
    return {"trace": trace, "findings": findings, "rule_checks": rule_checks, "analysis_ms": round((monotonic() - started) * 1000, 2),
            "disputes": pending, "context_hits": context_hits}


def trial_result(job, result):
    from policy_engine.risk import policy_decision
    from policy_engine.rules import classify_direction
    trial = job.payload["trial"]
    direction = classify_direction(trial["sender"], trial["recipients"], trial["internal_domains"])
    from app.evidence import unique_findings
    findings = unique_findings(result["findings"])
    with observed_scope('Объединение результатов', 'aggregation'):
        evaluations = [policy_decision(policy, findings, direction, trial["sender"]) for policy in trial["policies"]]
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    from policy_engine.trial_presentation import extraction_incomplete
    submitted_at = parse_datetime(trial.get("submitted_at", ""))
    if submitted_at is not None and timezone.is_aware(submitted_at):
        result["elapsed_ms"] = round((timezone.now() - submitted_at).total_seconds() * 1000, 2)
    incomplete = (extraction_incomplete(trial.get("extraction", [])) or
                  any(step.get("coverage") != "full" for step in result["trace"]) or review_needed(result))
    limited = any(step.get("coverage") == "targeted" for step in result["trace"])
    result["decision"] = {"limited": limited, "complete": not incomplete, "incident": any(matches for matches, _ in evaluations),
                          "risk": max((hit["risk"] for matches, _ in evaluations for hit in matches), default=0),
                          "review": incomplete,
                          "policies": [detail for _, detail in evaluations]}
    with observed_scope('Итоговое решение', 'decision') as event:
        if event is not None:
            event['result'] = 'Сработал' if result['decision']['incident'] else 'Неопределённый результат' if incomplete else 'Не сработал'
    result.pop("findings", None)
    current = locked_current(job.pk, job.token)
    current.payload = {key: value for key, value in current.payload.items() if key not in {"parts", "references"}}
    if "configuration" in current.payload:
        current.payload["configuration"] = {k: v for k, v in current.payload["configuration"].items() if k != "attachment_ocr"}
    current.save(update_fields=["payload"])
    finish(job.pk, job.token, result)


def review_needed(result):
    return any((step["coverage"] == "incomplete") or
               any(window["state"] in {"review", "disputed", "incomplete"} for window in step["windows"])
               for step in result["trace"])


@transaction.atomic
def persist(job, result, *, terminal=False):
    if not terminal:
        locked_current(job.pk, job.token)
    if "trial" in job.payload:
        result['findings'] = apply_context_roles(result['findings'], result.get('context_hits', {}), job.payload.get('configuration', {'groups': []}))
        if not terminal:
            trial_result(job, result)
        return
    source = Content.objects.get(pk=job.payload["content_id"])
    message = Message.objects.select_for_update().filter(pk=job.payload["message_id"]).first()
    if not message or not same_generation(message, source):
        if not terminal:
            finish(job.pk, job.token, {"superseded": True})
        return
    current = message.content
    analysis = dict(current.analysis)
    from app.evidence import unique_findings
    checked = {b["category"]["id"] for b in source.analysis.get("configuration_snapshot", {}).get("groups", []) if grouped(b)}
    result['findings'] = apply_context_roles(result['findings'], result.get('context_hits', {}), source.analysis.get('configuration_snapshot', {'groups': []}))
    analysis["findings"] = unique_findings([hit for hit in analysis["findings"]
        if not hit.get("detection_group") and not (hit.get("category") in checked and hit.get("source", "").startswith("custom-"))]
        + result["findings"])
    analysis.pop("grouped_detection_pending", None)
    from app.check_diagnostics import analysis_limit_summary, manual_review_only
    limits = (analysis_limit_summary(result["trace"], result.get("rule_checks", []))
              if not terminal and not result["disputes"] and analysis.get("core_analysis_status") == "ANALYZED"
              else None)
    analysis["grouped_detection"] = {"trace": result["trace"], "rule_checks": result.get("rule_checks", []),
                                     "ocr_quality": limits["ocr"] if limits else None,
                                     "scope_limits": limits["scope"] if limits else None,
                                     "review_only": (analysis.get("core_analysis_status") == "ANALYZED"
                                                     and manual_review_only(result["trace"])),
                                     "needs_review": review_needed(result),
                                     "pending_llm": bool(result["disputes"])}
    errors = [e for e in analysis.get("engine_errors", []) if e.get("engine") != "grouped"]
    partial = any(step["coverage"] == "incomplete" for step in result["trace"]) or review_needed(result)
    if partial:
        errors.append({"engine": "grouped", "error": "incomplete_detection"})
        message.status = "PARTIAL"
    analysis["engine_errors"] = errors
    from app.check_diagnostics import execution_diagnostics
    analysis["execution_diagnostics"] = execution_diagnostics(analysis)
    content, _ = Content.objects.get_or_create(
        normalized_sha=hashlib.sha256(("grouped:" + str(job.pk) + ":" + current.pk).encode()).hexdigest(),
        defaults={"text": current.text, "analysis": analysis, "version": current.version})
    message.content = content
    message.save(update_fields=["content", "status"])
    from policy_engine.service import request_evaluation
    request_evaluation(message.pk, "grouped:" + str(job.pk))
    if not terminal:
        horizon_scores = [rule.get("score") for step in result["trace"] for window in step["windows"]
                          for rule in window.get("rules", []) if rule["kind"] == "horizon"
                          and rule.get("reason_code") not in {"attachment_rule_limit", "mail_direction_excluded"}]
        output = {"content_id": content.pk, "needs_review": review_needed(result)}
        if horizon_scores:
            output["horizon"] = "OK" if all(score is not None for score in horizon_scores) else "PARTIAL"
        finish(job.pk, job.token, output)


def read_inputs(job):
    if "trial" in job.payload:
        return job.payload["parts"], job.payload["configuration"], job.payload.get("references", [])
    source = Content.objects.get(pk=job.payload["content_id"])
    message = Message.objects.select_related("content").get(pk=job.payload["message_id"])
    if not same_generation(message, source):
        return None
    from records.models import Attachment
    config = source.analysis["configuration_snapshot"]
    from pipeline.attachment_cache import file_route
    attachments = Attachment.objects.filter(message_id=message.pk).values_list(
        "pk", "details", "blob_sha_ref_id", "name", "mime")
    ocr = {identifier: details for identifier, details, *_ in attachments}
    identities = {identifier: [sha, *file_route(name, mime)]
                  for identifier, _, sha, name, mime in attachments}
    representations = source.analysis.get('body_representations', [])
    if not representations:
        from app.semantic_text import body_representations
        reconstructed, recovered = body_representations(bytes(message.original_sha_ref.data))
        if reconstructed == documents(source, message.pk)[0][2]:
            representations = recovered
    return [("subject", "", message.subject), *documents(source, message.pk)], {
        **config, "attachment_ocr": ocr, "attachment_identity": identities,
        "body_representations": representations}, source.analysis["findings"] + source.analysis.get('visual_candidates', []) + source.analysis.get('detector_candidates', []) + source.analysis.get('semantic_candidates', [])


@tracked
@trial_execution('Анализ сообщения', 'analysis')
def run(job):
    inputs = read_inputs(job)
    if inputs is None:
        finish(job.pk, job.token, {"superseded": True})
        return
    parts, config, references = inputs
    config = restore_ml_bindings(config)
    result = analyze(parts, config, references)
    from pipeline.llm_control import active, configuration
    options = configuration() if result["disputes"] else {}
    llm_allowed = result["disputes"] and active(options) and (
        "trial" not in job.payload or job.payload["trial"]["allow_llm"])
    if llm_allowed:
        with transaction.atomic():
            locked_current(job.pk, job.token)
            from pipeline.llm_control import fingerprint
            next_job = enqueue("llm.grouped", {**job.payload, "group_job": str(job.pk),
                               **({'previous_trial_job': str(job.pk)} if job.payload.get('trial') else {}),
                               "configuration_fingerprint": fingerprint(options)}, "group-llm:" + str(job.pk), max_attempts=1)
            if "trial" in job.payload:
                current = locked_current(job.pk, job.token)
                current.payload = {key: value for key, value in current.payload.items()
                                   if key not in {"parts", "references"}}
                if "configuration" in current.payload:
                    current.payload["configuration"] = {k: v for k, v in current.payload["configuration"].items() if k != "attachment_ocr"}
                current.save(update_fields=["payload"])
            finish(job.pk, job.token, {"next_job": str(next_job.pk), "group_result": result})
    else:
        for dispute in result.pop("disputes"):
            a, b = dispute["trace"]
            step = result["trace"][a]
            # Optional arbitration is skipped if no LLM is available/allowed.
            # An explicitly selected direct LLM detector remains a required check.
            optional = not dispute.get("direct")
            step.setdefault("coverage_before_arbitration", step["coverage"])
            step["coverage"] = "incomplete"
            step.pop("ocr_quality_limited", None)
            step.pop("scope_limited", None)
            step["windows"][b].update(state="review", llm={"status": "skipped" if optional else "unavailable",
                "reason_code": "llm_optional_skipped" if optional else "llm_unavailable"})
        persist(job, {**result, "disputes": []})


@trial_execution('LLM-арбитраж', 'llm')
def adjudicate(job):
    from app.llm_analyzer import score_rules
    from pipeline.llm_control import configuration, current_matches, fingerprint
    from pipeline.models import WorkItem
    result = WorkItem.objects.get(pk=job.payload["group_job"], kind__in=("neural.grouped", "analysis.grouped"), status="DONE").output["group_result"]
    inputs = read_inputs(job)
    if inputs is None:
        finish(job.pk, job.token, {"superseded": True})
        return
    parts, config, _ = inputs
    filenames = {identifier: name for identifier, name, _ in parts}
    texts = {identifier: text for identifier, _, text in parts}
    filtered_texts = {identifier: filter_ocr_text(text, config.get("attachment_ocr", {}).get(identifier, {}), name)[0]
                    for identifier, name, text in parts}
    subject, body = texts.get("subject", ""), texts.get("body", "")
    options = configuration()
    buckets = {b["category"]["id"]: b for b in config["groups"] if grouped(b)}
    from time import monotonic

    from app.text_normalizer import DEFAULTS
    norm_options = DEFAULTS | config.get("settings", {}).get("normalizer", {})
    if not config.get("settings", {}).get("detectors", {}).get("normalizer", True):
        norm_options = {**norm_options, "enabled": False}
    from pipeline.config import limits
    llm_started = monotonic()
    deadline = llm_started + min(240, limits("llm")["soft"] - 5)
    arbitration_count = 0
    for index, dispute in enumerate(result.pop("disputes")):
        a, b = dispute["trace"]
        observation = result["trace"][a]["windows"][b]
        observation["state"] = "review"
        bucket = buckets[dispute["category"]]
        category = bucket["category"]
        group = dispute["group"]
        current = Category.objects.filter(pk=category["id"], active=True).first()
        frozen = {r["id"]: (r["kind"], r["config"]) for r in bucket["rules"] if r["id"] in group["rules"]}
        live = {r.pk: (r.kind, r.config) for r in CategoryRule.objects.filter(
            category=current, enabled=True, pk__in=group["rules"])} if current else {}
        if (not current or live != frozen or len(live) != len(group["rules"]) or deadline - monotonic() < 2
                or ("trial" not in job.payload and effective_groups({"id": current.pk, "combination": current.combination, "match_mode": current.match_mode}, list(CategoryRule.objects.filter(category=current).order_by("priority", "created_at", "id").values("id", "kind", "enabled"))) != effective_groups(category, bucket["rules"]))
                or (group.get("llm_model") and group["llm_model"] != options.get("model"))
                or fingerprint(options) != job.payload["configuration_fingerprint"] or not current_matches(options)
                or ("trial" in job.payload and not job.payload["trial"]["allow_llm"])):
            result["trace"][a]["coverage"] = "incomplete"
            result["trace"][a].pop("ocr_quality_limited", None)
            result["trace"][a].pop("scope_limited", None)
            observation["llm"] = {"status": "unavailable"}
            continue
        if "trial" not in job.payload and read_inputs(job) is None:
            finish(job.pk, job.token, {"superseded": True})
            return
        identifier = str(index)
        use_filtered = all(g.get("scope") != "document" for g in effective_groups(category, bucket["rules"]))
        text = project((filtered_texts if use_filtered else texts)[dispute["document_id"]],
                       filenames[dispute["document_id"]], config.get("attachment_ocr", {}).get(dispute["document_id"]),
                       representations=config.get('body_representations', ()) if dispute['document_id'] == 'body' else ())
        llm_start, llm_end = dispute.get("llm_start", dispute["start"]), dispute.get("llm_end", dispute["end"])
        fragment = text[llm_start:llm_end]
        limit = options["max_chars"]
        if not fragment.strip() or (len(fragment) > limit and not dispute.get("direct")):
            result["trace"][a]["coverage"] = "incomplete"
            result["trace"][a].pop("ocr_quality_limited", None)
            result["trace"][a].pop("scope_limited", None)
            observation["llm"] = {"status": "unavailable"}
            continue
        before = text[max(0, llm_start - 200):llm_start]
        after = text[llm_end:llm_end + 200]
        payload = "\n".join((fragment, before, after, subject, body))[:limit]
        request_options = options | {"timeout_seconds": min(options["timeout_seconds"],
                                                               max(2, int(deadline - monotonic())))}
        if dispute.get("direct"):
            if len(fragment) > limit:
                result["trace"][a]["coverage"] = "incomplete"
                result["trace"][a].pop("ocr_quality_limited", None)
                result["trace"][a].pop("scope_limited", None)
            direct_rules = [r for r in bucket["rules"] if r["id"] in dispute["direct"]]
            specs = [{"id": r["id"], "category": category["name"], "criterion": r["config"]["criterion"]}
                     for r in direct_rules]
            from app.llm_analyzer import BATCH_SIZE
            predictions = {}
            errors = []
            for offset in range(0, len(specs), BATCH_SIZE):
                if deadline - monotonic() < 2 or not current_matches(options):
                    errors.append("llm_unavailable")
                    break
                batch_options = request_options | {"timeout_seconds": min(options["timeout_seconds"],
                    max(2, int(deadline - monotonic())))}
                tick = monotonic()
                batch, failures = observed_call('LLM: ' + ', '.join(spec['id'] for spec in specs[offset:offset + BATCH_SIZE]),
                                              'llm', score_rules, fragment, specs[offset:offset + BATCH_SIZE], batch_options,
                                              norm_options)
                duration = round((monotonic() - tick) * 1000, 2)
                for item in observation["rules"]:
                    if item.get("id") in {spec["id"] for spec in specs[offset:offset + BATCH_SIZE]}:
                        item.update(batch_duration_ms=duration, model=options.get("model", ""),
                                    input_excerpt=fragment[:options["max_chars"]],
                                    model_input_text=str(fragment[:options["max_chars"]]))
                predictions.update(batch)
                errors.extend(failures)
            if errors:
                result["trace"][a]["coverage"] = "incomplete"
                result["trace"][a].pop("ocr_quality_limited", None)
                result["trace"][a].pop("scope_limited", None)
            scores, thresholds, evidence = dispute["scores"], dispute["thresholds"], dispute["evidence"]
            for row in direct_rules:
                key = row["id"]
                prediction = predictions.get(key)
                if prediction is None:
                    result["trace"][a]["coverage"] = "incomplete"
                    result["trace"][a].pop("ocr_quality_limited", None)
                    result["trace"][a].pop("scope_limited", None)
                    continue
                scores[key] = prediction["confidence"]
                thresholds[key] = row["config"].get("min_confidence", .75)
                evidence[key] = [{**_make_finding(SimpleNamespace(**category), SimpleNamespace(**row),
                    fragment, "custom-llm", confidence=scores[key]), "start": llm_start,
                    "end": llm_end, "model": prediction["model"],
                    "coordinate_source": "prepared_text", "model_input_text": str(fragment[:options['max_chars']])}]
            for row, item in zip([r for key in group["rules"] for r in bucket["rules"] if r["id"] == key],
                                 observation["rules"]):
                if row["id"] in dispute["direct"]:
                    item.update(check_status=("matched" if scores[row["id"]] >= thresholds[row["id"]] else "not_matched")
                                if row["id"] in scores else "error")
                    if row["id"] not in scores:
                        item.update(reason_code="llm_unavailable", error="llm_unavailable")
                item.update(score=scores.get(row["id"]), threshold=(group["lower"] if row["id"] == group.get("leader") else
                    group["support_threshold"] if row["id"] == group.get("supporter") else thresholds.get(row["id"]))
                    if group["mode"] == "priority" else thresholds.get(row["id"]))
            if group["mode"] == "priority":
                state = priority_result(group, scores)
                matched = {key for key, threshold in ((group["leader"], group["lower"]),
                    (group["supporter"], group["support_threshold"])) if scores.get(key, -1) >= threshold}
                if group.get("legacy_priority") and state == "confirmed" and scores.get(group["leader"], -1) >= group["upper"]:
                    matched = {group["leader"]}
            else:
                matched = {key for key, value in scores.items() if value >= thresholds[key]}
                state = ("confirmed" if matched and (group["mode"] == "any" or len(matched) == len(group["rules"]))
                         else "review" if len(scores) != len(group["rules"]) else "negative")
            benign = set(dispute.get('benign_omissions', []))
            if (benign and state in {'review', 'incomplete'}
                    and set(scores) == set(group['rules']) - benign):
                state = 'not_applicable'
            for row in direct_rules:
                if row['config'].get('evidence_role') in ('context', 'confirmation', 'required'):
                    result.setdefault('context_hits', {}).setdefault(row['id'], []).extend(
                        {**h, 'document_id': dispute['document_id']} for h in evidence.get(row['id'], [])
                        if row['id'] in matched)
            dispute["hits"] = [{**hit, "document_id": dispute["document_id"], "filename": dispute["filename"],
                "detection_group": group["title"], "confirmation": state}
                for key in matched if next(r for r in bucket['rules'] if r['id'] == key)['config'].get('evidence_role', 'detection') == 'detection'
                for hit in evidence.get(key, [])]
            observation["state"] = state
            if state in {"confirmed", "incident"}:
                result["findings"].extend(dispute["hits"])
            if state != "disputed":
                continue
        if arbitration_count >= MAX_DISPUTES or deadline - monotonic() < 2 or not current_matches(options):
            result["trace"][a]["coverage"] = "incomplete"
            result["trace"][a].pop("ocr_quality_limited", None)
            result["trace"][a].pop("scope_limited", None)
            observation["state"] = "review"
            observation["llm"] = {"status": "unavailable"}
            continue
        request_options["timeout_seconds"] = min(options["timeout_seconds"], max(2, int(deadline - monotonic())))
        payload = prepare(payload)
        arbitration_count += 1
        tick = monotonic()
        predictions, errors = observed_call(group['title'], 'llm', score_rules, payload, [{"id": identifier, "category": category["name"],
            "criterion": group["llm_criterion"]}], request_options, norm_options)
        prediction = predictions.get(identifier)
        if errors or prediction is None:
            result["trace"][a]["coverage"] = "incomplete"
            result["trace"][a].pop("ocr_quality_limited", None)
            result["trace"][a].pop("scope_limited", None)
            observation["llm"] = {"status": "unavailable"}
            continue
        agreed = prediction["confidence"] >= group["llm_threshold"]
        observation["state"] = "llm_confirmed" if agreed else "llm_rejected"
        observation["llm"] = {"status": observation["state"], "score": prediction["confidence"],
                              "threshold": group["llm_threshold"], "model": prediction["model"],
                              "reason": prediction.get("reason", ""), "criterion": group["llm_criterion"],
                              "duration_ms": round((monotonic() - tick) * 1000, 2),
                              "input_excerpt": payload[:min(limit, 2000)], "input_chars": min(len(payload), limit),
                              "preview_truncated": min(len(payload), limit) > 2000}
        observation['llm']['model_input_text'] = str(payload[:limit])
        if agreed:
            result["findings"].extend({**hit, "confirmation": "llm_confirmed", "adjudication": observation["llm"]}
                                      for hit in dispute["hits"])
    result["llm_ms"] = round((monotonic() - llm_started) * 1000, 2)
    persist(job, {**result, "disputes": []})


def terminal_failure(job):
    if "trial" in job.payload:
        return
    backup = {}
    if job.kind == "llm.grouped":
        from pipeline.models import WorkItem
        backup = WorkItem.objects.filter(pk=job.payload["group_job"]).values_list("output", flat=True).first() or {}
    result = backup.get("group_result", {"trace": [{"coverage": "incomplete", "windows": [
        {"state": "review"}], "document": "Письмо", "group": "Группы правил"}], "findings": []})
    for item in result.pop("disputes", []):
        a, b = item["trace"]
        result["trace"][a]["coverage"] = "incomplete"
        result["trace"][a].pop("ocr_quality_limited", None)
        result["trace"][a].pop("scope_limited", None)
        result["trace"][a]["windows"][b].update(state="review", llm={"status": "unavailable"})
    persist(job, {**result, "disputes": []}, terminal=True)
