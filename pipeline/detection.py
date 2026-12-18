"""Deterministic detection adapter; optional/unported checks remain explicit."""

import hashlib
import json
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction

from pipeline.evidence import configuration, without_grouped
from pipeline.mail_exclusions import SECURITY_CATEGORIES, ScopeChanged, analysis_configuration
from pipeline.models import WorkItem
from pipeline.parser_client import call
from pipeline.parser_errors import ParserUnavailable
from pipeline.services import finish, locked_current
from records.models import Address, Attachment, Content, Message


def detect(job):
    upstream = WorkItem.objects.get(pk=job.payload["ocr_job_id"], status="DONE")
    if upstream.kind != "ocr.complete" or upstream.payload["message_id"] != job.payload["message_id"]:
        raise ValueError("Invalid detection dependency")
    text = upstream.output["text"]
    message = Message.objects.select_related("original_sha_ref").get(pk=job.payload["message_id"])
    attachments = list(Attachment.objects.filter(
        pk__in=upstream.output["attachment_ids"], message=message,
    ).select_related("blob_sha_ref"))
    if len(attachments) != len(upstream.output["attachment_ids"]):
        raise ValueError("Missing detection attachment evidence")
    candidate = message.mail_exclusion
    config, excluded = analysis_configuration(candidate, configuration)
    extraction = WorkItem.objects.get(pk=upstream.payload["extraction_job_id"], status="DONE")
    parsed = WorkItem.objects.get(pk=extraction.payload["parse_job_id"], status="DONE")
    documents = [{"id": "body", "text": parsed.output["text"]}] + [
        {"id": row.pk, "text": row.text} for row in attachments
    ]
    result = call("detection_evidence", json.dumps({
        "text": text, "configuration": without_grouped(config),
        "documents": documents,
        "attachments": [{"id": row.pk, "name": row.name, "text": row.text, "status": row.status} for row in attachments],
    }).encode())
    if not isinstance(result.get("findings"), list) or not isinstance(result.get("version"), str):
        raise ValueError("Invalid detection response")
    errors = list(result.get("engine_errors", []))
    findings = list(result["findings"])
    # Reference the existing configuration snapshot; don't duplicate rule configs.
    config_sha = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    rules = {rule["id"] for group in config.get("groups", []) for rule in group["rules"]}
    for finding in findings:
        if finding.get("rule_id") in rules:
            finding["configuration_sha256"] = config_sha
    enabled = config["settings"].get("detectors", {})
    skipped = set(result.get("skipped_checks", [])) | {"ml", "llm", "semantic", 'horizon'}
    objects = [("message.eml", bytes(message.original_sha_ref.data))] + [
        (row.name, bytes(row.blob_sha_ref.data)) for row in attachments
    ]
    av_states = []
    if enabled.get("antivirus", True):
        from app.antivirus import scan

        av_config = SimpleNamespace(clamav_host=settings.MICE_CLAMAV_HOST, clamav_port=settings.MICE_CLAMAV_PORT)
        for name, data in objects:
            try:
                av = scan(data, name, config=av_config)
                av_states.append(av["status"])
                document_id = next((r.pk for r in attachments if r.name == name and bytes(r.blob_sha_ref.data) == data), 'body')
                findings.extend({**h, 'document_id': document_id} for h in av['findings'])
            except Exception as exc:
                av_states.append("FAILED")
                errors.append({"engine": "antivirus", "error": type(exc).__name__})
    else:
        skipped.add("antivirus")
    for document_id, name, data in [("body", "body.txt", parsed.output["text"].encode())] + [
        (row.pk, row.name, bytes(row.blob_sha_ref.data)) for row in attachments
    ]:
        if not enabled.get("static_files", True) and not enabled.get("secrets", True):
            skipped.update({"static_files", "secrets"})
            continue
        try:
            import base64
            scanned = call("scan_configured", json.dumps({
                "data": base64.b64encode(data).decode(), "name": name,
                "engines": {key: enabled.get(key, True) for key in ("static_files", "secrets")},
            }).encode())
            findings.extend({**hit, "document_id": document_id} for hit in scanned["findings"])
            for engine, state in scanned["engines"].items():
                if state not in {"OK", "DISABLED"}:
                    errors.append({"engine": engine, "error": state})
        except ParserUnavailable:
            raise
        except Exception as exc:
            errors.append({"engine": "static_scan", "error": type(exc).__name__})
    for row in attachments:
        findings.extend(row.details.get("findings", []))
    from app.evidence import unique_findings
    from policy_engine.catalog import DETECTORS

    disabled = {category for key, value in DETECTORS.items() if not enabled.get(key, True) for category in value[2]}
    disabled.update(config.get("inactive_categories", []))
    findings = unique_findings(hit for hit in findings if hit["category"] not in disabled
                               and (not excluded or hit["category"] in SECURITY_CATEGORIES))
    from app.native_rules import DETECTOR_CODES
    candidates = [h for h in findings if config.get('explicit_native_rules') and h['category'] in DETECTOR_CODES]
    findings = [h for h in findings if h not in candidates]
    from app.analysis_status import classify_analysis

    status, status_skipped = classify_analysis(
        [(row.status, row.details) for row in attachments], av_states, [], [],
        antivirus_enabled=enabled.get("antivirus", True), ml_enabled=False,
        ocr_enabled=upstream.output.get("ocr_configuration", {}).get("enabled", settings.MICE_OCR_ENABLED),
    )
    if excluded:
        errors.extend({"engine": "antivirus", "error": state}
                      for state in av_states if state not in {"OK", "FOUND"})
    if errors:
        status = "PARTIAL"
    analysis = {
        "findings": findings, 'detector_candidates': candidates, "engine_errors": errors,
        "skipped_checks": sorted(skipped | set(status_skipped)),
        "normalization": result.get("normalization", {}),
        "configuration_snapshot": config, 'analysis_generation':str(job.pk),
        "configuration_sha256": config_sha,
        "semantic_body_length": len(parsed.output["text"]),
        "body_representations": parsed.output.get("body_representations", []),
        "grouped_detection_pending": len(without_grouped(config)["groups"]) != len(config["groups"]),
    }
    if excluded:
        analysis["mail_exclusion"] = excluded
    with transaction.atomic():
        locked_current(job.pk, job.token)
        message = Message.objects.select_for_update().get(pk=job.payload["message_id"])
        if excluded and message.mail_exclusion != candidate:
            raise ScopeChanged("mail_exclusion_scope_changed")
        content, _ = Content.objects.get_or_create(
            normalized_sha=hashlib.sha256((str(job.pk) + "\0" + text).encode()).hexdigest(),
            defaults={"text": text, "analysis": analysis, "version": result["version"]},
        )
        message.content = content
        message.status = status
        message.error = "Incomplete analysis; see engine_errors/attachments" if status == "PARTIAL" else None
        message.save(update_fields=["content", "status", "error"])
        for address in set([message.sender] + message.recipients):
            if address:
                Address.objects.get_or_create(email=address.lower())
        from pipeline.inference import route

        evaluation = route(message, "analysis:" + str(job.pk))
        finish(
            job.pk,
            job.token,
            {"content_id": content.pk, "policy_job_id": str(evaluation.pk), "status": status},
        )
