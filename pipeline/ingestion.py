"""Durable acceptance; source identity and blob identity serialize independently."""

import hashlib

from django.conf import settings
from django.db import connection, transaction

from pipeline.mail_exclusions import finish_excluded, intake_match
from pipeline.services import enqueue, finish, locked_current
from records.models import Blob, ImportRecord, MailEvent, Message


@transaction.atomic
def accept(data, source, source_key, name, envelope=None):
    if not data or len(data) > settings.MICE_MAX_MESSAGE_BYTES:
        raise ValueError("Invalid message size")
    if not source_key or len(source_key) > 2048 or len(name) > 1024:
        raise ValueError("Invalid source identity")
    digest = hashlib.sha256(data).hexdigest()
    with connection.cursor() as cursor:
        for key in sorted({"source:" + source_key, "blob:" + digest}):
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key])
    existing = ImportRecord.objects.filter(source_key=source_key).first()
    if existing:
        if existing.message.original_sha_ref_id != digest:
            raise ValueError("Source identity reused with different content")
        return existing
    Blob.objects.get_or_create(sha=digest, defaults={"data": data, "size": len(data)})
    exclusion = intake_match(data, source, envelope)
    message, created = Message.objects.select_for_update().get_or_create(
        original_sha_ref_id=digest,
        defaults={
            "mail_exclusion": exclusion,
            "format": "msg" if data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")) else "eml",
        },
    )
    event = MailEvent.objects.create(
        message=message, source=source, source_key=source_key, envelope=envelope or {}
    )
    record = ImportRecord.objects.create(
        source_key=source_key, name=name, status="SAVED", message=message, duplicate=not created
    )
    if created:
        _enqueue_analysis(message)
    elif message.mail_exclusion and not exclusion:
        # A duplicate from an ordinary channel must never inherit an exemption.
        # Workers already in flight check the same value again before publishing.
        message.mail_exclusion = {}
        if message.content_id and message.status in {"ANALYZED", "PARTIAL"}:
            message.status, message.error = "PENDING", None
            message.save(update_fields=["mail_exclusion", "status", "error"])
            _enqueue_analysis(message, event.pk)
        else:
            from pipeline.models import WorkItem

            message.save(update_fields=["mail_exclusion"])
            if not WorkItem.objects.filter(
                payload__message_id=message.pk, status__in=["PENDING", "RUNNING"],
                kind__in=["analysis.analyze", "ingestion.parse", "extraction.extract", "ocr.complete", "detection.detect"],
            ).exists():
                message.status, message.error = "PENDING", None
                message.save(update_fields=["status", "error"])
                _enqueue_analysis(message, event.pk)
    elif message.status in {"ANALYZED", "PARTIAL"}:
        from policy_engine.service import request_evaluation

        request_evaluation(message.pk, "delivery:" + event.pk)
    return record


def _enqueue_analysis(message, delivery_id=None):
    unified = getattr(settings, "MICE_UNIFIED_ANALYSIS_ENABLED", False)
    kind, prefix = ("analysis.analyze", "analysis:") if unified else ("ingestion.parse", "parse:")
    payload = {"message_id": message.pk}
    if delivery_id:
        payload["reanalysis"] = True
    enqueue(kind, payload, prefix + message.pk + (":" + delivery_id if delivery_id else ""))


def parse(job):
    from pipeline.parser_client import call

    message = Message.objects.select_related("original_sha_ref").get(pk=job.payload["message_id"])
    if finish_excluded(job, message):
        return
    parsed = call("mail", bytes(message.original_sha_ref.data))
    with transaction.atomic():
        locked_current(job.pk, job.token)
        message = Message.objects.select_for_update().get(pk=message.pk)
        if job.payload.get("reanalysis"):
            from pipeline.evidence import snapshot_attachments
            from records.models import Attachment

            snapshot_attachments(message)
            # Replacement and parse completion share the ownership-fenced commit.
            Attachment.objects.filter(message=message).delete()
        for key in ("subject", "sender", "recipients", "headers"):
            setattr(message, key, parsed[key])
        message.status = "PENDING"
        message.error = None
        message.save()
        attachments = []
        for name, mime, data in parsed["attachments"]:
            digest = hashlib.sha256(data).hexdigest()
            Blob.objects.get_or_create(sha=digest, defaults={"data": data, "size": len(data)})
            attachments.append({"name": name, "mime": mime, "blob_sha": digest})
        finish(
            job.pk,
            job.token,
            {
                "text": parsed["text"],
                "body_representations": parsed.get("body_representations", []),
                "attachments": attachments,
                "next_stage": "extraction",
            },
        )
        enqueue(
            "extraction.extract",
            {"message_id": message.pk, "parse_job_id": str(job.pk)},
            "extract:" + str(job.pk),
        )
