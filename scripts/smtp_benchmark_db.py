"""Database operations for smtp_benchmark.py, executed in the MICE runtime."""

import json
import os
import sys
from collections import defaultdict
from datetime import timezone

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mice.settings")


def cleanup(apply):
    from django.db import connection, transaction
    from pipeline.models import Attempt, Dispatch, WorkItem
    from pipeline.smtp_config import STATUS_KEY
    from policy_engine.models import AnalysisRevision, Evaluation
    from records import models as r

    # Keep authors, training data and references. Django clears the optional
    # incident provenance on TrainingExample when its incident is removed.
    targets = {
        "evaluations": Evaluation.objects.all(),
        "analysis_revisions": AnalysisRevision.objects.all(),
        "dispatches": Dispatch.objects.all(),
        "attempts": Attempt.objects.all(),
        "work_items": WorkItem.objects.all(),
        "legacy_jobs": r.Job.objects.all(),
        "read_receipts": r.ReadReceipt.objects.all(),
        "comments": r.Comment.objects.all(),
        "notifications": r.Outbox.objects.all(),
        "incidents": r.Incident.objects.all(),
        "imports": r.ImportRecord.objects.all(),
        "mail_events": r.MailEvent.objects.all(),
        "attachments": r.Attachment.objects.all(),
        "messages": r.Message.objects.all(),
        "contents": r.Content.objects.all(),
        "mail_semantic_chunks": r.SemanticChunk.objects.filter(source_type__in=["content", "message", "attachment"]),
        "ocr_tests": r.OCRTestDocument.objects.all(),
        "audit": r.Audit.objects.all(),
        "diagnostics": r.Diagnostic.objects.all(),
        "metrics": r.Metric.objects.all(),
        "smtp_runtime_status": r.Setting.objects.filter(pk=STATUS_KEY),
        "non_reference_blobs": r.Blob.objects.exclude(pk__in=r.Reference.objects.values("blob_sha_ref_id")),
    }
    if not apply:
        return {
            "legal_hold": r.Message.objects.filter(legal_hold=True).count(),
            "rows": {name: rows.count() for name, rows in targets.items()},
        }
    with transaction.atomic():
        # Protect the legal-hold check and the reset even if a MICE process
        # outside the Compose project is accidentally still connected.
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            tables = sorted({rows.model._meta.db_table for rows in targets.values()} | {"references", "training_examples"})
            quoted = ", ".join(connection.ops.quote_name(table) for table in tables)
            cursor.execute(f"LOCK TABLE {quoted} IN SHARE ROW EXCLUSIVE MODE")
        if r.Message.objects.filter(legal_hold=True).exists():
            raise ValueError("В базе есть письма с legal hold. Очистка отменена.")
        allowed = {rows.model._meta.label for rows in targets.values()}
        deleted = {}
        for name, rows in targets.items():
            _, counts = rows.delete()
            unexpected = counts.keys() - allowed
            if unexpected:
                raise ValueError("Очистка затронула дополнительные таблицы: " + ", ".join(sorted(unexpected)))
            deleted[name] = counts.get(rows.model._meta.label, 0)
        return deleted


def configuration():
    from django.conf import settings
    from pipeline.config import GROUPS
    from pipeline.smtp_config import configuration as smtp_configuration
    from records.models import Category, Setting
    from app.category_catalog import LEGACY_ALIASES

    categories = dict(Category.objects.order_by("pk").values_list("pk", "name"))
    integration = Setting.objects.filter(pk="integrations").values_list("value", flat=True).first() or {}
    return {
        "smtp": smtp_configuration(),
        "categories": categories,
        "aliases": LEGACY_ALIASES,
        "analysis_workers": ["analysis"] if settings.MICE_UNIFIED_ANALYSIS_ENABLED else ["ingestion", "extraction", "ocr", "detection"],
        "queues": [name for group in GROUPS for name in (group, f"{group}.dead")],
        "notifications_enabled": any(row.get("enabled", True) for row in integration.get("destinations", [])),
    }


def purge_queues(names):
    from mice.celery import app

    purged = defaultdict(int)
    with app.connection_for_write() as broker:
        channel = broker.channel()
        for _ in range(3):
            state = [channel.queue_declare(name, passive=True) for name in names]
            if any(row.consumer_count for row in state):
                raise ValueError("RabbitMQ: во время очистки появился активный потребитель.")
            ready = [row.queue for row in state if row.message_count]
            if not ready:
                return dict(purged)
            for name in ready:
                purged[name] += channel.queue_purge(name)
        if any(channel.queue_declare(name, passive=True).message_count for name in names):
            raise ValueError("В очередях MICE остались задачи после очистки.")
    return dict(purged)


def seconds(start, end):
    return round((end - start).total_seconds(), 6) if start and end else None


def observe(prefix):
    from app.category_catalog import LEGACY_ALIASES
    from django.db.models import Min
    from django.db.models.fields.json import KeyTextTransform
    from pipeline.models import Attempt, WorkItem
    from policy_engine.models import Evaluation
    from records.models import Attachment, ImportRecord, Incident, MailEvent

    events = list(MailEvent.objects.filter(source="smtp", envelope__rcpt_tos__0__startswith=prefix)
                  .select_related("message").order_by("created_at", "pk"))
    message_ids = {event.message_id for event in events}
    optional_stages = {"horizon.infer", "semantic.detect", "ml.infer", "neural.infer", "llm.infer"}
    stages = optional_stages | {"analysis.analyze", "ingestion.parse", "extraction.extract", "ocr.complete",
                                "detection.detect", "policy.evaluate"}
    jobs = list(WorkItem.objects.filter(payload__message_id__in=message_ids, kind__in=stages).annotate(
        mail_id=KeyTextTransform("message_id", "payload"),
    ).defer("payload", "output").order_by("created_at", "pk"))
    by_message = defaultdict(list)
    for job in jobs:
        by_message[job.mail_id].append(job)
    evaluations = {
        (row.analysis.message_id, row.analysis.results["content_id"]): row
        for row in Evaluation.objects.filter(job__in=jobs).select_related("analysis", "job").only(
            "analysis__results", "analysis__message_id", "analysis__message_status", "job__finished_at",
        ).order_by("created_at", "pk")
    }
    first_attempt = dict(Attempt.objects.filter(job__in=jobs).values("job_id")
                         .annotate(first=Min("started_at")).values_list("job_id", "first"))
    duplicates = dict(ImportRecord.objects.filter(source_key__in=[event.source_key for event in events])
                      .values_list("source_key", "duplicate"))
    incidents = set(Incident.objects.filter(message_id__in=message_ids).values_list("message_id", flat=True))
    attachments = defaultdict(list)
    for message_id, status in Attachment.objects.filter(message_id__in=message_ids).values_list("message_id", "status"):
        attachments[message_id].append(status)

    result = {}
    for event in events:
        message = event.message
        mail_jobs = by_message[message.pk]
        duplicate = duplicates.get(event.source_key, False)
        root = next((job for job in mail_jobs if job.kind in {"analysis.analyze", "ingestion.parse"}), None)
        analysis = next((job for job in mail_jobs if job.kind in {"analysis.analyze", "detection.detect"}
                         and job.status == "DONE"), None)
        pending = any(job.status in {"PENDING", "RUNNING"} for job in mail_jobs)
        failed = [job for job in mail_jobs if job.status in {"DEAD", "CANCELLED"}]
        # Optional detectors can publish several revisions and enqueue their own
        # evaluations. Wait for them and compare the latest persisted content.
        evaluation = evaluations.get((message.pk, message.content_id)) if analysis and not pending else None
        if evaluation:
            findings = evaluation.analysis.results["analysis"]["findings"]
            categories = sorted({LEGACY_ALIASES.get(hit["category"], hit["category"]) for hit in findings})
            status = "PARTIAL" if any(job.kind in optional_stages for job in failed) else message.status
        else:
            categories = None
            status = "FAILED" if not pending and (failed or message.status == "FAILED") else "PENDING"
        completed = None
        if evaluation:
            completed = max([evaluation.job.finished_at] + [job.finished_at for job in mail_jobs
                            if job.kind in optional_stages and job.finished_at is not None])
        start = event.created_at
        accepted_at = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
        result[event.envelope["rcpt_tos"][0]] = {
            "message_id": message.pk,
            "accepted_at": accepted_at.isoformat(),
            "duplicate": duplicate,
            "status": status,
            "message_error": message.error,
            "categories": categories,
            "incident": message.pk in incidents if evaluation else None,
            "direction": event.direction,
            "queue_seconds": seconds(start, first_attempt.get(root.pk, root.started_at)) if root and not duplicate else None,
            "analysis_seconds": seconds(start, analysis.finished_at) if analysis and not duplicate else None,
            "processing_seconds": seconds(start, completed) if not duplicate else None,
            "attachment_statuses": sorted(attachments[message.pk]),
            "stages": [{"kind": job.kind, "status": job.status, "attempts": job.attempts,
                        "deferrals": job.deferrals, "error": job.error,
                        "seconds": seconds(first_attempt.get(job.pk, job.started_at), job.finished_at)}
                       for job in mail_jobs],
        }
    return result


def main():
    import django
    from django.db import OperationalError, connection, transaction

    django.setup()
    action, *options = sys.argv[1:]
    try:
        if action == "inspect":
            result = configuration() | cleanup(False)
        elif action == "clean":
            result = cleanup(True)
        elif action == "purge":
            result = purge_queues(options)
        elif action == "observe":
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                result = observe(options[0])
        else:
            raise ValueError(f"Неизвестная операция: {action}")
    except OperationalError:
        sys.exit("MICE не может подключиться к PostgreSQL или получить блокировку базы.")
    except ValueError as exc:
        sys.exit(str(exc))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
