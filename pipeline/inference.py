"""Optional sequential inference with immutable input content and fenced commits."""
from records.result_cache import tracked

import hashlib
import os
from types import SimpleNamespace

from django.db import transaction

from pipeline.services import enqueue, finish, locked_current
from records.models import CategoryRule, Content, InferenceArtifact, Message, MLModel


def enabled(engine):
    # Deployment gate is independent of legacy database flags. Defaults OFF.
    return os.environ.get("MICE_" + engine.upper() + "_INFERENCE_ENABLED", "false").lower() == "true"


def route(message, key, *, after_semantic=False, after_visual=False):
    from app.rule_groups import grouped
    from policy_engine.service import request_evaluation

    config = message.content.analysis.get("configuration_snapshot", {}) if message.content_id else {}
    if message.content_id and message.content.analysis.get("mail_exclusion"):
        # Preserve evaluation of saved exclusion evidence without starting any detectors.
        return request_evaluation(message.pk, key)
    if not after_semantic and not after_visual:
        from pipeline.visual_detection import schedule as schedule_visual
        job = schedule_visual(message, key)
        if job is not None:
            return job
    if not after_semantic and enabled("semantic"):
        from pipeline.semantic_detection import schedule
        job = schedule(message, key)
        if job is not None:
            request_evaluation(message.pk, "before-semantic:" + key)
            return job
    if any(grouped(bucket) for bucket in config.get('groups', [])):
        from pipeline.grouped_detection import worker_kind
        return enqueue(worker_kind(config), {'message_id': message.pk, 'content_id': message.content_id},
                       'grouped:' + key, max_attempts=1)
    if enabled("ml") and config.get("settings", {}).get("detectors", {}).get("ml", True):
        from app.rule_scope import rule_allowed

        buckets = config.get("groups", [])
        if not config.get("explicit_ml_bindings"):
            # Pending work may still carry a snapshot predating the migration.
            buckets = [{"category": {"id": rule.category_id, "mail_directions": rule.category.mail_directions},
                        "rules": [{"kind": rule.kind, "config": rule.config}]}
                       for rule in CategoryRule.objects.filter(
                           enabled=True, category__active=True, category__mode="builtin",
                           category__unified_rules=False, config__legacy_standalone=True).select_related("category")]
        bindings = {}
        for bucket in buckets:
            category = bucket["category"]
            if category["id"] in config.get("inactive_categories", []):
                continue
            for rule in bucket["rules"]:
                if rule.get("config", {}).get("legacy_standalone") and rule_allowed(category, rule, config.get("mail_direction")):
                    bindings.setdefault(rule["config"]["model_sha256"], set()).add(category["id"])
        candidates = MLModel.objects.filter(artifact_sha256__in=bindings).defer("artifact").order_by("created_at", "pk")
        models = {row.artifact_sha256: {"id": row.pk, "engine": row.engine, "category_id": row.category_id,
                   "active": True, "metrics": row.metrics, "sha256": row.artifact_sha256,
                   "eligible": row.eligible, "artifact_size": row.artifact_size,
                   "inference_config": row.inference_config}
                  for row in candidates.iterator(chunk_size=100)}
        if models:
            request_evaluation(message.pk, "before-inference:" + key)
            normalizer = config.get("settings", {}).get("normalizer", {})
            use_rut5 = normalizer.get("enabled") and normalizer.get("apply_neural") and normalizer.get("rut5_enabled")
            kind = "neural.infer" if use_rut5 or any(row["engine"] != "tfidf" for row in models.values()) else "ml.infer"
            return enqueue(kind, {"message_id": message.pk, "content_id": message.content_id,
                                  "snapshot": {"models": list(models.values()),
                                               "bindings": {models[sha]["id"]: sorted(bindings[sha]) for sha in models}}}, "inference:" + key)
    return request_evaluation(message.pk, key)


@tracked
def run(job):
    engine = "ml"
    snapshot = job.payload["snapshot"]
    source = Content.objects.get(pk=job.payload["content_id"])
    analysis = {**source.analysis}
    findings, errors, predictions = [], [], []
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
                                              inference_config=metadata.get('inference_config', {}),
                                              artifact=ArtifactRef(metadata['sha256'], size)))
            from pipeline.semantic_detection import documents
            message = Message.objects.get(pk=job.payload['message_id'])
            representations = source.analysis.get('body_representations', [])
            if not representations:
                from app.semantic_text import body_representations
                reconstructed, recovered = body_representations(bytes(message.original_sha_ref.data))
                if reconstructed == documents(source, message.pk)[0][2]:
                    representations = recovered
            from app.normalizer_pipeline import normalized_input
            settings = analysis.get("configuration_snapshot", {}).get("settings", {})
            normalizer = settings.get("normalizer", {}) if settings.get("detectors", {}).get("normalizer", True) else {}
            normalized_subject = normalized_input(message.subject, normalizer)
            from pipeline.attachment_cache import file_route
            from records.models import Attachment
            identities = {pk: [sha, *file_route(name, mime)] for pk, sha, name, mime in
                          Attachment.objects.filter(message_id=message.pk).values_list(
                              "pk", "blob_sha_ref_id", "name", "mime")}
            analysis['ml_skipped_documents'] = []
            for identifier, filename, document_text in documents(source, job.payload['message_id']):
                if not document_text.strip():
                    analysis['ml_skipped_documents'].append({'document_id': identifier, 'filename': filename, 'reason': 'no_extracted_text'})
                    continue
                from app.table_text import project, SKIP
                prepared = project(document_text, filename, representations=representations if identifier == 'body' else ())
                if prepared.stats.get('skip_reason') == SKIP:
                    analysis['ml_skipped_documents'].append({'document_id': identifier, 'filename': filename, 'reason': SKIP})
                    continue
                prepared = normalized_input(prepared, normalizer)
                from app.attachment_sampling import model_window_limit
                attachment = identifier not in {'body', 'subject'}
                local, failures = infer_models(models, prepared, subject=normalized_subject if identifier == 'body' else '',
                    **({'attachment': True, 'sample_limit': model_window_limit(),
                        'attachment_identity': identities.get(identifier)} if attachment else {}))
                if any(prediction.get('coverage') == 'sampled' for prediction in local):
                    errors.append({'document_id': identifier, 'error': 'attachment_sampling'})
                if prepared.stats.get('normalization', {}).get('rut5', {}).get('error'):
                    errors.append({'document_id': identifier, 'error': 'rut5_normalization_unavailable'})
                predictions.extend({**p, 'document_id':identifier, 'filename':filename} for p in local)
                errors.extend({**e, 'document_id':identifier} for e in failures)
            # Preserve original prediction metadata; policy ML rules consume
            # predictions separately from deterministic findings.
            analysis["ml_predictions"] = predictions
            builtin = {row["id"] for row in snapshot.get("categories", []) if row["mode"] == "builtin"}
            for prediction in predictions:
                targets = snapshot["bindings"].get(prediction["model_id"], []) if "bindings" in snapshot else builtin
                if prediction["matched"] and prediction["category"] in targets:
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
    else:
        # The job was scheduled while enabled; disabling before execution is not a negative result.
        errors.append({"engine": engine, "error": "deployment_disabled_after_enqueue"})
    errors = [{"engine": engine, **error} for error in errors]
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
        from app.check_diagnostics import execution_diagnostics
        analysis["execution_diagnostics"] = execution_diagnostics(analysis)
        content, _ = Content.objects.get_or_create(
            normalized_sha=hashlib.sha256((str(job.pk) + "\0" + source.pk).encode()).hexdigest(),
            defaults={"text": source.text, "analysis": analysis, "version": source.version},
        )
        message.content = content
        if errors:
            message.status = "PARTIAL"
        message.save(update_fields=["content", "status"])
        from policy_engine.service import request_evaluation

        following = request_evaluation(message.pk, "inference:" + str(job.pk))
        finish(job.pk, job.token, {"content_id": content.pk, "next_job_id": str(following.pk), "engine": engine})
