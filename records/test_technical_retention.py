from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from identity.models import User
from pipeline.config import TECHNICAL_RETENTION_KIND, TECHNICAL_RETENTION_SCHEDULE
from pipeline.models import Attempt, Dispatch, PeriodicSchedule, WorkItem
from pipeline.services import claim, enqueue, fail, retry
from pipeline.tasks import periodic
from policy_engine.models import AnalysisRevision, Evaluation
from records import technical_retention as retention
from records.models import Audit, Blob, Diagnostic, Incident, MailEvent, Message, Metric, Setting


def schedule():
    return PeriodicSchedule.objects.get_or_create(pk=TECHNICAL_RETENTION_SCHEDULE, defaults={
        "kind": TECHNICAL_RETENTION_KIND, "interval_seconds": 3600,
    })[0]


def finished(kind="maintenance.resources", at=None, **fields):
    key = f"periodic:{retention.PERIODIC[kind]}:{uuid4()}" if kind in retention.PERIODIC else str(uuid4())
    return WorkItem.objects.create(**({"kind": kind, "queue": "maintenance", "deduplication_key": key,
                                      "status": "DONE", "finished_at": at} | fields))


def start(**payload):
    return claim(enqueue(TECHNICAL_RETENTION_KIND, payload, f"technical-preview:{uuid4()}").pk, "test")


def on_other_connection(job):
    try:
        retention.cleanup(job)
    finally:
        connections.close_all()


class TechnicalRetentionTests(TransactionTestCase):
    def setUp(self):
        self.now = timezone.now()
        self.old = self.now - timedelta(days=40)
        schedule()
        Setting.objects.update_or_create(pk=retention.CONFIG_KEY, defaults={"value": {"mode": "delete"}})

    def run_cleanup(self, **payload):
        job = start(**payload)
        with patch.object(retention.timezone, "now", return_value=self.now):
            retention.cleanup(job)
        job.refresh_from_db()
        self.assertEqual(job.status, "DONE")
        return job.output

    def test_ttl_boundaries_and_original_states(self):
        recent_created = self.now - timedelta(minutes=5)
        old_resource = finished(at=self.old, created_at=recent_created)
        old_recovery = finished("maintenance.recover", self.old)
        recent_done = finished(at=self.now - timedelta(hours=24), created_at=self.old)
        business_schedule = finished("maintenance.retention", self.now - timedelta(days=7, seconds=1))
        business_boundary = finished("maintenance.retention", self.now - timedelta(days=7))
        dead = finished(TECHNICAL_RETENTION_KIND, self.now - timedelta(days=31), status="DEAD")
        dead_boundary = finished(TECHNICAL_RETENTION_KIND, self.now - timedelta(days=30), status="DEAD")
        preserved = [recent_done, business_boundary, dead_boundary, finished()]
        for status in ("PENDING", "RUNNING", "DEAD", "CANCELLED", "UNKNOWN"):
            preserved.append(finished(at=self.old, status=status))
        preserved.append(finished(at=self.old, deduplication_key="external-stable-key"))
        preserved.append(finished("maintenance.unknown", self.old))
        preserved.append(finished(at=self.old, deadline=self.now))
        for model, ttl in ((Metric, 7), (Diagnostic, 14)):
            fields = {"values": {}} if model is Metric else {"level": "INFO", "event": "operation"}
            model.objects.create(created_at=self.now - timedelta(days=ttl, seconds=1), service="analysis", **fields)
            model.objects.create(created_at=self.now - timedelta(days=ttl), service="analysis", **fields)
        outcome = self.run_cleanup()
        counts = {kind: row["deleted"] for kind, row in outcome["totals"].items()}
        self.assertEqual(counts, {"periodic": 2, "done": 1, "failed": 1, "metrics": 1, "diagnostics": 1})
        self.assertFalse(WorkItem.objects.filter(pk__in=[old_resource.pk, old_recovery.pk, business_schedule.pk, dead.pk]).exists())
        self.assertEqual(WorkItem.objects.filter(pk__in=[row.pk for row in preserved]).count(), len(preserved))
        self.assertEqual(Metric.objects.count(), 1)
        self.assertEqual(Diagnostic.objects.count(), 1)
        with self.assertRaises(ValueError):
            retry(dead_boundary.pk)
        self.assertEqual(retry(next(row.pk for row in preserved if row.status == "DEAD" and row.kind != TECHNICAL_RETENTION_KIND)).status, "PENDING")

    def test_deduplication_and_related_data_are_preserved(self):
        blob = Blob.objects.create(sha="x" * 64, data=b"body", size=4)
        other_blob = Blob.objects.create(sha="y" * 64, data=b"held", size=4)
        message = Message.objects.create(original_sha_ref=blob, status="ANALYZED", format="eml")
        held = Message.objects.create(original_sha_ref=other_blob, status="ANALYZED", format="eml", legal_hold=True)
        event = MailEvent.objects.create(message=message, source="test", source_key="event")
        incident = Incident.objects.create(message=message, event=event, findings=[])
        revision = AnalysisRevision.objects.create(message=message, fingerprint="test", detector_version="test",
                                                   message_status="ANALYZED", results={})
        foreign = finished(at=self.old)
        evaluation = Evaluation.objects.create(job=foreign, analysis=revision, policy_revisions=[], policy_snapshot=[], settings_snapshot={})
        retained = finished(at=self.old, deduplication_key="stable-repeat")
        self.assertEqual(enqueue(retained.kind, {}, retained.deduplication_key).pk, retained.pk)
        audited = finished(at=self.old)
        audit = Audit.objects.create(target=str(audited.pk), actor="admin", action="job_retry", created_at=self.old)
        unfinished = finished(at=self.old)
        Dispatch.objects.create(job=unfinished, generation=0)
        attempt_open = finished(at=self.old)
        Attempt.objects.create(job=attempt_open, number=1, token=uuid4(), worker="test")
        protected = finished("extraction.extract", self.old, deduplication_key="extract:busy", payload={"message_id": message.pk})
        WorkItem.objects.create(kind="ocr.complete", queue="ocr", deduplication_key="ocr:busy", status="DEAD",
                                payload={"message_id": message.pk, "extraction_job_id": str(protected.pk)})
        held_job = finished("detection.detect", self.old, deduplication_key="detect:held", payload={"message_id": held.pk})
        # Explicit dependency is honored even for an old malformed cross-message pointer.
        linked = finished(at=self.old)
        WorkItem.objects.create(kind="unknown", queue="maintenance", status="UNKNOWN", deduplication_key="unknown-dep",
                                payload={"parse_job_id": str(linked.pk)})
        done = finished(at=self.old)
        Attempt.objects.create(job=done, number=1, token=uuid4(), worker="test", finished_at=self.old)
        Dispatch.objects.create(job=done, generation=0, published_at=self.old)
        output = self.run_cleanup()
        self.assertEqual(output["totals"]["periodic"]["deleted"], 1)
        self.assertEqual(output["dependents"], {"attempts": 1, "dispatches": 1})
        for protected_row in [message, held, incident, audit, evaluation, revision, retained, foreign,
                              audited, unfinished, attempt_open, protected, held_job, linked]:
            protected_row.refresh_from_db()
        self.assertTrue(held.legal_hold)
        self.assertEqual(enqueue(retained.kind, {}, retained.deduplication_key).pk, retained.pk)
        retry(WorkItem.objects.get(deduplication_key="ocr:busy").pk)

    def test_successful_internal_stage_can_expire(self):
        blob = Blob.objects.create(sha="z" * 64, data=b"body", size=4)
        message = Message.objects.create(original_sha_ref=blob, status="ANALYZED", format="eml")
        done = finished("neural.infer", self.old, payload={"message_id": message.pk}, deduplication_key="inference:analysis:test")
        root = finished("analysis.analyze", self.old, payload={"message_id": message.pk}, deduplication_key="analysis:root")
        self.assertEqual(self.run_cleanup()["totals"]["done"]["deleted"], 1)
        self.assertFalse(WorkItem.objects.filter(pk=done.pk).exists())
        root.refresh_from_db()
        message.refresh_from_db()
        self.assertEqual(message.status, "ANALYZED")

    def test_read_only_preview_and_repeated_runs(self):
        row = finished(at=self.old)
        row_before = WorkItem.objects.values().get(pk=row.pk)
        preview = self.run_cleanup(dry_run=True)
        self.assertEqual(preview["totals"]["periodic"], {"candidates": 1, "deleted": 0})
        self.assertEqual(WorkItem.objects.values().get(pk=row.pk), row_before)
        self.assertEqual(self.run_cleanup()["totals"]["periodic"]["deleted"], 1)
        self.assertEqual(self.run_cleanup()["totals"]["periodic"]["deleted"], 0)
        self.assertEqual(set(Setting.objects.get(pk=retention.RESULT_KEY).value), {"last", "preview"})

    def test_checkpoint_counts_survive_a_failed_batch_and_retry(self):
        for _ in range(3):
            finished(at=self.old)
        job = start()
        original = retention.batch
        sizes = []

        def fail_second_pass(current, kind, progress, deadline):
            before = WorkItem.objects.filter(kind="maintenance.resources").count()
            if kind == "periodic" and sizes:
                raise RuntimeError("crash after checkpoint")
            result = original(current, kind, progress, deadline)
            if kind == "periodic":
                sizes.append(before - WorkItem.objects.filter(kind="maintenance.resources").count())
            return result

        with patch.object(retention, "BATCH_SIZE", 1), patch.object(retention, "batch", side_effect=fail_second_pass):
            with self.assertRaises(RuntimeError):
                retention.cleanup(job)
        self.assertEqual(sizes, [1])
        job.refresh_from_db()
        self.assertEqual(job.output["totals"]["periodic"]["deleted"], 1)
        fail(job.pk, job.token, "RuntimeError")
        WorkItem.objects.filter(pk=job.pk).update(available_at=timezone.now())
        with patch.object(retention, "BATCH_SIZE", 1):
            retention.cleanup(claim(job.pk, "retry"))
        job.refresh_from_db()
        self.assertEqual(job.output["totals"]["periodic"]["deleted"], 3)

    def test_concurrent_runner_and_status_transition(self):
        running = start()
        candidate = finished(at=self.old)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(hashtext('mice-technical-retention'))")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(on_other_connection, running).result(timeout=10)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtext('mice-technical-retention'))")
        running.refresh_from_db()
        self.assertEqual(running.output, {"skipped": "already_running"})
        next_run = start()
        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            WorkItem.objects.select_for_update().get(pk=candidate.pk)
            pool.submit(on_other_connection, next_run).result(timeout=10)
            WorkItem.objects.filter(pk=candidate.pk).update(status="PENDING", finished_at=None)
        self.assertEqual(self.run_cleanup()["totals"]["periodic"]["candidates"], 0)
        candidate.refresh_from_db()
        self.assertEqual(candidate.status, "PENDING")

    def test_pause_between_batches_and_on_a_queued_run(self):
        for _ in range(2):
            finished(at=self.old)
        original = retention.batch

        def pause_after_batch(job, kind, progress, deadline):
            result = original(job, kind, progress, deadline)
            if kind == "periodic":
                retention.save_configuration(retention.DEFAULTS | {"mode": "off"}, "test-admin")
            return result

        with patch.object(retention, "BATCH_SIZE", 1), patch.object(retention, "batch", side_effect=pause_after_batch):
            outcome = self.run_cleanup()
        self.assertEqual(outcome["issue"], "configuration_changed")
        self.assertEqual(outcome["totals"]["periodic"]["deleted"], 1)
        self.assertEqual(self.run_cleanup(), {"skipped": "disabled"})
        preview = self.run_cleanup(dry_run=True)
        self.assertEqual(preview["totals"]["periodic"], {"candidates": 1, "deleted": 0})
        self.assertEqual(Setting.objects.get(pk=retention.RESULT_KEY).value["last"], outcome)

    def test_budget_and_periodic_schedule_deduplication(self):
        row = finished(at=self.old)
        job = start()
        with patch.object(retention, "TIME_BUDGET", 0):
            retention.cleanup(job)
        job.refresh_from_db()
        self.assertEqual(job.output["issue"], "time_limit")
        row.refresh_from_db()
        due = schedule()
        due.next_due = self.now - timedelta(seconds=1)
        due.save(update_fields=["next_due"])
        periodic.run(str(due.pk))
        periodic.run(str(due.pk))
        self.assertEqual(WorkItem.objects.filter(deduplication_key__startswith=f"periodic:{due.pk}:").count(), 1)


class TechnicalRetentionPageTests(TestCase):
    def setUp(self):
        schedule()
        self.admin = User.objects.create_user(username="retention-admin", password="password", role="admin")
        self.viewer = User.objects.create_user(username="retention-viewer", password="password", role="observer")
        self.url = reverse("retention-page")
        self.form = {"action": "technical-save"} | {f"technical-{key}": value for key, value in retention.DEFAULTS.items()}

    def test_migration_seeds_safe_mode_and_preserves_a_custom_legacy_ttl(self):
        seed = import_module("pipeline.migrations.0008_technical_retention").seed
        Setting.objects.filter(pk=retention.CONFIG_KEY).delete()
        PeriodicSchedule.objects.filter(pk=TECHNICAL_RETENTION_SCHEDULE).delete()
        Setting.objects.create(pk="retention", value={"metrics_days": 90, "logs_days": 30})
        seed(apps, SimpleNamespace(connection=connection))
        self.assertEqual(retention.configuration(), retention.DEFAULTS | {"metrics_days": 90})
        self.assertEqual(Setting.objects.get(pk="retention").value, {"metrics_days": 90, "logs_days": 30})
        self.assertEqual(schedule().interval_seconds, 3600)

    def test_access_csrf_settings_and_manual_preview(self):
        client = Client(enforce_csrf_checks=True)
        def login(user):
            client.force_login(user)
            session = client.session
            session["mice_access_version"] = user.access_version
            session.save()

        login(self.viewer)
        self.assertEqual(client.get(self.url, secure=True).status_code, 403)
        login(self.admin)
        accepted = client.get(self.url, secure=True)
        self.assertContains(accepted, "Хранение и очистка технических данных")
        self.assertEqual(client.post(self.url, self.form, secure=True).status_code, 403)
        token = client.cookies["mice_csrf"].value
        form = self.form | {"csrfmiddlewaretoken": token}
        invalid = client.post(self.url, form | {"technical-done_days": 0}, secure=True, HTTP_REFERER="https://testserver/")
        self.assertEqual(invalid.status_code, 400)
        result = client.post(self.url, form | {"technical-mode": "off", "technical-interval_minutes": 90},
                             secure=True, HTTP_REFERER="https://testserver/")
        self.assertEqual(result.status_code, 302)
        current = schedule()
        self.assertFalse(current.enabled)
        self.assertEqual(current.interval_seconds, 5400)
        self.assertTrue(Audit.objects.filter(action="technical_retention_config", actor=self.admin.pk).exists())
        result = client.post(self.url, form | {"action": "technical-preview"}, secure=True, HTTP_REFERER="https://testserver/")
        self.assertEqual(result.status_code, 302)
        self.assertEqual(WorkItem.objects.get(kind=TECHNICAL_RETENTION_KIND).payload, {"dry_run": True})
