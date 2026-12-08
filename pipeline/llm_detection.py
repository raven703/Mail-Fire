"""External LLM evidence on the existing durable LLM queue.

Raw per-rule scores are cached per MIME document and combined by the existing
category evaluator, including when sibling ML/Horizon jobs finish later.
"""
import hashlib
import time

from django.db import transaction

from app.llm_analyzer import BATCH_SIZE, score_rules, validate_rule
from app.text_normalizer import DEFAULTS as NORMALIZER_DEFAULTS
from pipeline.llm_control import connection_options, current_matches, rule_specs
from pipeline.services import finish, locked_current
from records.models import CategoryRule, Content, Message

MAX_REQUESTS = 32


def same_generation(message, source):
    return (message.status != "PENDING" and message.content_id
            and message.content.text == source.text
            and message.content.analysis.get("analysis_generation") == source.analysis.get("analysis_generation")
            and message.content.analysis.get("configuration_snapshot") == source.analysis.get("configuration_snapshot"))


def authorized(job, source, options, specs):
    if not current_matches(options):
        return False
    current = Message.objects.select_related("content").filter(pk=job.payload["message_id"]).first()
    if not current or not same_generation(current, source):
        return False
    # A rule disabled/deleted/edited after scheduling cannot authorize transfer.
    rows = {r.pk: r for r in CategoryRule.objects.filter(pk__in=[s["id"] for s in specs],
            enabled=True, category__active=True, kind="llm").select_related("category")}
    frozen = {r["id"]: (b["category"]["id"], r) for b in source.analysis["configuration_snapshot"]["groups"] for r in b["rules"]}
    return all(s["id"] in rows
               and rows[s["id"]].category.mode in {"custom", "rules", "ml"}
               and rows[s["id"]].category_id == frozen[s["id"]][0]
               and rows[s["id"]].category.name == s["category"]
               and rows[s["id"]].config == frozen[s["id"]][1]["config"]
               for s in specs)


def collect(job, source, parts, options):
    config = source.analysis.get("configuration_snapshot", {})
    try:
        specs = rule_specs(config)
        for group in config.get("groups", []):
            for rule in group["rules"]:
                if rule["kind"] == "llm":
                    validate_rule(rule["config"])
    except (ValueError, KeyError, TypeError):
        return {}, [{"engine": "llm", "error": "invalid_rule_configuration"}]
    predictions, errors = {}, []
    normalizer = NORMALIZER_DEFAULTS | config.get("settings", {}).get("normalizer", {})
    if not config.get("settings", {}).get("detectors", {}).get("normalizer", True):
        normalizer["enabled"] = False
    from pipeline.config import limits
    deadline = time.monotonic() + min(240, limits("llm")["soft"] - 5)
    requests = 0
    for identifier, filename, text in parts:
        if not text.strip():
            continue
        predictions[identifier] = {}
        for offset in range(0, len(specs), BATCH_SIZE):
            batch = specs[offset:offset + BATCH_SIZE]
            if requests >= MAX_REQUESTS or deadline - time.monotonic() < 2:
                errors.append({"engine": "llm", "error": "request_budget_exceeded"})
                return predictions, errors
            if not authorized(job, source, options, batch):
                errors.append({"engine": "llm", "error": "configuration_changed_or_disabled"})
                return predictions, errors
            request_options = options | {"timeout_seconds": min(options["timeout_seconds"],
                                                                 max(2, int(deadline - time.monotonic())))}
            local, failures = score_rules(text, batch, request_options, normalizer)
            requests += 1
            predictions[identifier].update(local)
            errors.extend({"engine": "llm", "document_id": identifier, "error": err} for err in failures)
    return predictions, errors


def persist(job, source, parts, predictions, errors, *, terminal=False):
    if not terminal:
        locked_current(job.pk, job.token)
    message = Message.objects.select_for_update().filter(pk=job.payload["message_id"]).first()
    if not message or not same_generation(message, source):
        if not terminal:
            finish(job.pk, job.token, {"superseded": True})
        return
    current = message.content
    analysis = dict(current.analysis)
    config = analysis["configuration_snapshot"]
    # Preserve unrelated findings and use the exact same category evaluator
    # used by ML/Horizon. Missing scores never become negative or positive.
    if parts is not None:
        from app.evidence import unique_findings
        from pipeline.horizon_detection import evaluate_documents
        cache = {r["document_id"]: r.get("predictions", {}) for r in
                 analysis.get("horizon_detection", {}).get("checks", [])}
        custom, _, _ = evaluate_documents(parts, config, analysis.get("ml_predictions", []),
            cached=cache, references=analysis.get("findings", []), llm_cached=predictions)
        from pipeline.evidence import without_grouped
        affected = {b["category"]["id"] for b in without_grouped(config).get("groups", [])
                    if any(r["kind"] == "llm" for r in b["rules"])}
        analysis["findings"] = unique_findings([f for f in analysis.get("findings", [])
            if not (f.get("category") in affected and f.get("source", "").startswith("custom-"))]
            + [f for f in custom if f["category"] in affected])
    analysis["llm_detection"] = {"status": "PARTIAL" if errors else "OK", "predictions": predictions}
    analysis["engine_errors"] = [e for e in analysis.get("engine_errors", []) if e.get("engine") != "llm"] + errors
    analysis["skipped_checks"] = sorted((set(analysis.get("skipped_checks", [])) - {"llm"}) |
                                       ({"llm"} if errors else set()))
    content, _ = Content.objects.get_or_create(
        normalized_sha=hashlib.sha256(("llm:" + str(job.pk) + "\0" + current.pk).encode()).hexdigest(),
        defaults={"text": current.text, "analysis": analysis, "version": current.version})
    message.content = content
    if errors:
        message.status = "PARTIAL"
        message.error = "Incomplete analysis; see engine_errors/attachments"
    message.save(update_fields=["content", "status", "error"])
    from policy_engine.service import request_evaluation
    following = request_evaluation(message.pk, "llm:" + str(job.pk))
    if not terminal:
        finish(job.pk, job.token, {"engine": "llm", "content_id": content.pk,
                                  "next_job_id": str(following.pk), "status": analysis["llm_detection"]["status"]})


def run(job):
    snapshot = job.payload.get("snapshot", {})
    source = Content.objects.get(pk=job.payload["content_id"])
    from pipeline.semantic_detection import documents
    # Legacy queued global jobs must never make external calls under the new contract.
    if snapshot.get("llm_rule_contract") != 1:
        with transaction.atomic():
            locked_current(job.pk, job.token)
            finish(job.pk, job.token, {"engine": "llm", "skipped": "legacy_global_routing_removed"})
        return
    current = Message.objects.select_related("content").filter(pk=job.payload["message_id"]).first()
    if not current or not same_generation(current, source):
        with transaction.atomic():
            finish(job.pk, job.token, {"superseded": True})
        return
    options = connection_options(snapshot.get("settings", {}).get("llm_analyzer", {}))
    parts = documents(source, job.payload["message_id"])
    predictions, errors = collect(job, source, parts, options)
    with transaction.atomic():
        persist(job, source, parts, predictions, errors)


def terminal_failure(job):
    if job.payload.get("snapshot", {}).get("llm_rule_contract") != 1:
        return
    source = Content.objects.filter(pk=job.payload.get("content_id")).first()
    if source:
        persist(job, source, None, {}, [{"engine": "llm", "error": "worker_terminal_failure"}], terminal=True)
