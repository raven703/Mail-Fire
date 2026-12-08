"""Optional sequential inference with immutable input content and fenced commits."""

import hashlib
import os
import logging
import resource
import time
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q

from pipeline.services import enqueue, finish, locked_current
from records.models import Content, InferenceArtifact, Message, MLModel, Setting


logger = logging.getLogger(__name__)


def enabled(engine):
    # Deployment gate is independent of legacy database flags. Defaults OFF.
    return os.environ.get("MICE_" + engine.upper() + "_INFERENCE_ENABLED", "false").lower() == "true"


def route(message, key, *, after_semantic=False, after_horizon=False):
    from app.rule_groups import grouped
    from pipeline.evidence import without_grouped
    snapshot_config = message.content.analysis.get("configuration_snapshot", {}) if message.content_id else {}
    grouped_categories = [bucket["category"]["id"] for bucket in snapshot_config.get("groups", []) if grouped(bucket)]
    if not after_semantic and not after_horizon and grouped_categories:
        from pipeline.grouped_detection import worker_kind
        enqueue(worker_kind(snapshot_config), {"message_id": message.pk, "content_id": message.content_id},
                "grouped:" + key, max_attempts=1)
    if not after_horizon and not after_semantic and enabled('horizon'):
        from pipeline.horizon_detection import schedule
        job = schedule(message, key)
        if job is not None:
            # Continue every other detector immediately; optional worker can be absent.
            route(message, key, after_semantic=after_semantic, after_horizon=True)
            return job
    if not after_semantic and enabled("semantic"):
        from pipeline.semantic_detection import schedule
        job = schedule(message, key)
        if job is not None:
            # Optional inference must never hold deterministic findings hostage
            # when its worker is stopped. Evaluate them now; semantic completion
            # queues a newer evaluation through the existing fenced path.
            from policy_engine.service import request_evaluation
            request_evaluation(message.pk, "before-semantic:" + key)
            return job
    from pipeline.llm_control import active as llm_active, has_rules
    config = without_grouped(snapshot_config)
    llm_requested = has_rules(config) and llm_active()
    ml_requested = enabled("ml") and config.get("settings", {}).get("detectors", {}).get("ml", True)
    kind = "ml.infer" if ml_requested else "llm.infer" if llm_requested else None
    if kind:
        from policy_engine.service import request_evaluation
        request_evaluation(message.pk, 'before-inference:' + key)
        model_snapshots = []
        configured_rules = [r for b in config.get('groups', []) for r in b['rules']
                            if ml_requested and r['kind'] == 'ml' and r['config'].get('model_sha256')]
        selected_hashes = {r['config']['model_sha256'] for r in configured_rules}
        if ml_requested:
            started = time.monotonic()
            candidates = MLModel.objects.filter(
                (Q(active=True) & ~Q(category_id__in=grouped_categories)) |
                Q(eligible=True, artifact_sha256__in=selected_hashes)).defer('artifact')
            for row in candidates.order_by("pk").iterator(chunk_size=100):
                sha = row.artifact_sha256
                model_snapshots.append({"id": row.pk, "engine": row.engine, "category_id": row.category_id, 'active': row.active,
                                        "metrics": row.metrics, "sha256": sha, "eligible": row.eligible,
                                        'artifact_size': row.artifact_size})
            logger.info('ml_snapshot models=%s artifact_bytes=0 seconds=%.6f peak_rss_bytes=%s',
                        len(model_snapshots), time.monotonic() - started,
                        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
        snapshot = {
            "models": model_snapshots,
            "settings": {row.pk: row.value for row in Setting.objects.filter(pk__in=["llm_analyzer", "normalizer"])},
        }
        if llm_requested:
            snapshot["llm_rule_contract"] = 1
        if configured_rules:
            snapshot['ml_rules'] = configured_rules
            missing = selected_hashes - {m['sha256'] for m in model_snapshots}
            if missing:
                snapshot['missing_models'] = sorted(missing)
        if getattr(message, 'subject', ''):
            snapshot['subject'] = message.subject
        from records.models import Category

        snapshot["categories"] = list(Category.objects.filter(active=True).values("id", "name", "mode"))
        if any(row["engine"] in {"setfit", "rubert"} for row in snapshot["models"]):
            kind = "neural.infer"
        return enqueue(kind, {"message_id": message.pk, "content_id": message.content_id, "snapshot": snapshot}, "inference:" + key)
    from policy_engine.service import request_evaluation

    return request_evaluation(message.pk, key)


def run(job):
    if job.kind == "llm.infer":
        from pipeline.llm_detection import run as run_llm
        return run_llm(job)
    engine = "ml"
    snapshot = job.payload["snapshot"]
    source = Content.objects.get(pk=job.payload["content_id"])
    analysis = {**source.analysis}
    findings, errors, predictions = [], [], []
    errors.extend({'engine': 'ml', 'model_sha256': sha, 'error': 'configured_model_unavailable'}
                  for sha in snapshot.get('missing_models', []))
    if enabled(engine):
        if engine == "ml":
            from app.ml_runtime import infer_models

            models = []
            for metadata in snapshot["models"]:
                from app.model_cache import ArtifactRef
                size = metadata.get('artifact_size')
                if size is None:
                    # Durable jobs created before this migration have no size.
                    # Read PostgreSQL's bytea length, never the bytea itself.
                    from django.db.models.functions import Length
                    size = InferenceArtifact.objects.filter(pk=metadata['sha256']).annotate(
                        size=Length('data')).values_list('size', flat=True).first()
                if size is None:
                    errors.append({"model_id": metadata["id"], "error": "snapshot_artifact_unavailable"})
                    continue
                models.append(SimpleNamespace(id=metadata["id"], engine=metadata["engine"], active=metadata.get('active', True),
                                              category_id=metadata["category_id"], metrics=metadata["metrics"],
                                              eligible=metadata.get('eligible', True),
                                              artifact=ArtifactRef(metadata['sha256'], size)))
            from pipeline.semantic_detection import documents
            analysis['ml_skipped_documents'] = []
            for identifier, filename, document_text in documents(source, job.payload['message_id']):
                if not document_text.strip():
                    analysis['ml_skipped_documents'].append({'document_id': identifier, 'filename': filename, 'reason': 'no_extracted_text'})
                    continue
                if snapshot.get('ml_rules'):
                    local, failures = infer_models(models, document_text, rules=snapshot['ml_rules'], subject=snapshot.get('subject', ''))
                else:
                    local, failures = infer_models(models, document_text)
                predictions.extend({**p, 'document_id':identifier, 'filename':filename} for p in local)
                errors.extend({**e, 'document_id':identifier} for e in failures)
            # Preserve original prediction metadata; policy ML rules consume
            # predictions separately from deterministic findings.
            analysis["ml_predictions"] = predictions
            builtin = {row["id"] for row in snapshot["categories"] if row["mode"] == "builtin"}
            for prediction in predictions:
                if prediction["matched"] and prediction["category"] in builtin:
                    findings.append({
                        "category": prediction["category"], "rule_id": "ml-classification", "risk": 50,
                        "confidence": prediction["confidence"], "start": 0, "end": 0, "excerpt": "", 'document_id':prediction.get('document_id','body'),
                        "source": "supervised-ml", "version": prediction.get("model_id", ""), 'ml_engine':prediction.get('engine'),
                        "reason": "Вероятностная классификация; не доказательство утечки", "status": "ANALYZED",
                    })
            # Re-evaluate existing category rules per document below. Parser
            # availability must not block optional local-model evidence.
            if models:
                analysis["engine_errors"] = [e for e in analysis.get("engine_errors", []) if e.get("engine") != "category_ml"]
        analysis["skipped_checks"] = [value for value in analysis.get("skipped_checks", []) if value != engine]
    analysis["findings"] = analysis.get("findings", []) + findings
    analysis["engine_errors"] = analysis.get("engine_errors", []) + errors
    analysis["inference_snapshot"] = snapshot
    with transaction.atomic():
        locked_current(job.pk, job.token)
        message = Message.objects.select_for_update().get(pk=job.payload["message_id"])
        if message.content_id != source.pk:
            current = message.content
            if (message.status == 'PENDING' or current.text != source.text or
                    current.analysis.get('analysis_generation') != source.analysis.get('analysis_generation') or
                    current.analysis.get('configuration_snapshot') != source.analysis.get('configuration_snapshot')):
                finish(job.pk, job.token, {"superseded": True})
                return
            # A sibling optional detector completed, not a new extraction.
            analysis = {**current.analysis, **{k:v for k,v in analysis.items() if k in {'ml_predictions','inference_snapshot','ml_skipped_documents'}}}
            analysis['findings'] = list(current.analysis.get('findings', [])) + findings
            analysis['engine_errors'] = list(current.analysis.get('engine_errors', [])) + errors
        if engine == 'ml' and analysis.get('configuration_snapshot', {}).get('groups'):
            from app.evidence import unique_findings
            from pipeline.horizon_detection import evaluate_documents
            from pipeline.semantic_detection import documents
            cached = {r['document_id']: r.get('predictions', {}) for r in analysis.get('horizon_detection', {}).get('checks', [])}
            custom, _, _ = evaluate_documents(documents(source, message.pk), analysis['configuration_snapshot'], predictions,
                cached=cached, references=analysis.get('findings', []),
                llm_cached=analysis.get('llm_detection', {}).get('predictions', {}))
            analysis['findings'] = unique_findings([f for f in analysis['findings'] if f.get('detection_group') or not f.get('source','').startswith('custom-')] + custom)
        content, _ = Content.objects.get_or_create(
            normalized_sha=hashlib.sha256((str(job.pk) + "\0" + source.pk).encode()).hexdigest(),
            defaults={"text": source.text, "analysis": analysis, "version": source.version},
        )
        message.content = content
        if errors:
            message.status = "PARTIAL"
        message.save(update_fields=["content", "status"])
        # Publish local evidence independently of the optional LLM worker.
        # LLM completion requests another evaluation through its existing path.
        from policy_engine.service import request_evaluation
        from pipeline.llm_control import current_matches

        following = request_evaluation(message.pk, "inference:" + str(job.pk))
        if (snapshot.get("llm_rule_contract") == 1
                and current_matches(snapshot.get("settings", {}).get("llm_analyzer", {}))):
            following = enqueue("llm.infer", {"message_id": message.pk, "content_id": content.pk, "snapshot": snapshot}, "llm:" + str(job.pk))
        finish(job.pk, job.token, {"content_id": content.pk, "next_job_id": str(following.pk), "engine": engine})