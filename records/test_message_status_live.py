import json
from types import SimpleNamespace

from django.db import connection
from django.test import RequestFactory, TestCase, SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.template.loader import get_template
from django.urls import reverse

from pipeline.models import WorkItem
from policy_engine.models import AnalysisRevision, Evaluation
from records.messages import message_statuses
from records.models import Blob, Content, Incident, MailEvent, Message


class LiveStatusAccessTests(SimpleTestCase):
    def request(self, ids, authenticated=True, allowed=True):
        request = RequestFactory().get(reverse("message-statuses"), {"id": ids})
        request.user = SimpleNamespace(is_authenticated=authenticated,
            has_perm=lambda perm: allowed and perm == "identity.access_mice")
        return request

    def test_requires_workspace_access_and_bounds_ids(self):
        self.assertEqual(message_statuses(self.request(["id"], authenticated=False)).status_code, 302)
        self.assertEqual(message_statuses(self.request(["id"], allowed=False)).status_code, 403)
        for ids in (["id"] * 51, ["a" * 37], [""]):
            self.assertEqual(message_statuses(self.request(ids)).status_code, 400)
        response = message_statuses(self.request([]))
        self.assertEqual(json.loads(response.content), {"rows": {}})
        self.assertIn("no-store", response["Cache-Control"])

    def test_templates_compile(self):
        for name in ("identity/base.html", "records/messages.html",
                     "records/incidents.html", "records/_message_tabs.html",
                     "records/_message_status_badge.html",
                     "records/_message_card_header.html", "records/incident.html"):
            with self.subTest(template=name):
                self.assertIsNotNone(get_template(name))


class LiveStatusDatabaseTests(TestCase):
    def setUp(self):
        blob = Blob.objects.create(sha="a" * 64, size=1, data=b"x")
        self.content = Content.objects.create(normalized_sha="b" * 64,
            text="private body", analysis={"analysis_generation": "current"})
        self.mail = Message.objects.create(original_sha_ref=blob, content=self.content,
            format="eml", status="PENDING", subject="private subject", sender="private sender")
        other_blob = Blob.objects.create(sha="c" * 64, size=1, data=b"y")
        self.other = Message.objects.create(original_sha_ref=other_blob, format="eml")

    def get_rows(self, ids=None):
        request = RequestFactory().get(reverse("message-statuses"),
                                       {"id": ids if ids is not None else [self.mail.pk]})
        request.user = SimpleNamespace(is_authenticated=True,
            has_perm=lambda perm: perm == "identity.access_mice")
        response = message_statuses(request)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("private", response.content.decode())
        return json.loads(response.content)["rows"]

    def test_core_and_current_dlp_status_then_risk(self):
        self.assertEqual(self.get_rows()[self.mail.pk]["state"], "PENDING")
        core = WorkItem.objects.create(kind="analysis.analyze", queue="analysis",
            status="RUNNING", deduplication_key="core", payload={"message_id": self.mail.pk})
        self.assertEqual(self.get_rows()[self.mail.pk]["state"], "PROCESSING")
        core.status = "DONE"
        core.save(update_fields=["status"])
        self.mail.status = "ANALYZED"
        self.mail.save(update_fields=["status"])
        self.assertEqual(self.get_rows()[self.mail.pk]["state"], "UNKNOWN")
        stage = WorkItem.objects.create(kind="neural.grouped", queue="analysis",
            status="RUNNING", deduplication_key="grouped",
            payload={"message_id": self.mail.pk, "content_id": self.content.pk})
        self.assertEqual(self.get_rows()[self.mail.pk]["state"], "PROCESSING")
        stage.status = "DONE"
        stage.save(update_fields=["status"])
        revision = AnalysisRevision.objects.create(message=self.mail, fingerprint="d" * 64,
            detector_version="1", message_status="ANALYZED", results={"content_id": self.content.pk})
        policy = WorkItem.objects.create(kind="policy.evaluate", queue="policy",
            status="DONE", deduplication_key="policy",
            payload={"message_id": self.mail.pk, "analysis_id": str(revision.pk)},
            output={"evaluation_complete": True})
        Evaluation.objects.create(job=policy, analysis=revision, policy_revisions=[], policy_snapshot=[],
            decisions=[], settings_snapshot={"incident_assessment": {"incomplete": False}})
        event = MailEvent.objects.create(message=self.mail, source="test", source_key="live-status")
        Incident.objects.create(message=self.mail, event=event, risk=90, findings=[])
        row = self.get_rows()[self.mail.pk]
        self.assertEqual(row, {"state": "ANALYZED", "label": "Обработано", "kind": "complete", "reason": "",
            "severity": "HIGH", "risk": 90, "attachments": 0, "incidents": 1})
        self.assertNotIn(self.other.pk, self.get_rows())

    def test_batched_scalar_queries_and_missing_id(self):
        with CaptureQueriesContext(connection) as queries:
            rows = self.get_rows([self.mail.pk, self.other.pk, "missing", self.mail.pk])
        self.assertEqual(set(rows), {self.mail.pk, self.other.pk})
        self.assertLessEqual(len(queries), 9)
        for query in queries:
            for field in ('"subject"', '"text"', '"recipients"', '"headers"', '"artifact"'):
                self.assertNotIn(field, query["sql"])


    def test_ocr_quality_limit_live_status_keeps_partial_and_risk(self):
        self.content.analysis.update(core_analysis_status="ANALYZED",
            grouped_detection={"ocr_quality": {"documents": 1, "accepted": 95, "skipped": 5},
                               "needs_review": True},
            engine_errors=[{"engine": "grouped", "error": "incomplete_detection"}])
        self.content.save(update_fields=["analysis"])
        self.mail.status = "PARTIAL"
        self.mail.save(update_fields=["status"])
        revision = AnalysisRevision.objects.create(message=self.mail, fingerprint="f" * 64,
            detector_version="1", message_status="PARTIAL", results={"content_id": self.content.pk})
        policy = WorkItem.objects.create(kind="policy.evaluate", queue="policy",
            status="DONE", deduplication_key="quality-policy",
            payload={"message_id": self.mail.pk, "analysis_id": str(revision.pk)},
            output={"evaluation_complete": True})
        Evaluation.objects.create(job=policy, analysis=revision, policy_revisions=[], policy_snapshot=[],
            decisions=[], settings_snapshot={"incident_assessment": {"incomplete": True}})
        event = MailEvent.objects.create(message=self.mail, source="test", source_key="quality-live")
        Incident.objects.create(message=self.mail, event=event, risk=90, findings=[])
        row = self.get_rows()[self.mail.pk]
        self.assertEqual((row["state"], row["label"]), ("PARTIAL", "Проверено с ограничениями"))
        self.assertEqual(row["kind"], "limited")
        self.assertIn("95 из 100", row["reason"])
        self.assertEqual((row["risk"], row["incidents"]), (90, 1))
        self.mail.refresh_from_db()
        self.assertEqual(self.mail.status, "PARTIAL")
