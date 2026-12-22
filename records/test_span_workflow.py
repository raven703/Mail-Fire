import json
import tempfile
import time
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import transaction
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from identity.models import User
from records.models import Audit, Category, MLModel, Setting, TrainingExample
from records.span_review import batch, check, key
from records import test_multitask_local as local


class ReviewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("review", role="admin", originals=True)
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        Category.objects.create(pk="tag", name="Tag")
        self.row = TrainingExample.objects.create(text="📬 Ёж и кот", labels=["tag"], group_sha="a"*64)
        self.url = reverse("models-page") + "?tab=examples"
        response = self.client.get(self.url, {"tab": "examples", "spans": self.row.pk})
        self.assertEqual(response.status_code, 200)
        self.item = response.context["annotation"]
        self.token = self.client.cookies["mice_csrf"].value

    def post(self, action, **data):
        return self.client.post(self.url, dict(action=action, csrfmiddlewaretoken=self.token, **data))

    def test_permissions(self):
        self.assertEqual(self.client.post(self.url, {"action": "span_save"}).status_code, 403)
        User.objects.filter(pk=self.user.pk).update(role="analyst")
        for action in ("span_export", "span_preview", "span_import"):
            self.assertEqual(self.post(action).status_code, 403)
        User.objects.filter(pk=self.user.pk).update(role="admin", originals=False)
        self.assertEqual(self.post("span_save").status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_review_exchange(self):
        original = TrainingExample.objects.values().get(pk=self.row.pk)
        item = dict(self.item, span_annotation_status="partial",
                    threat_spans=[dict(start=2, end=4), dict(start=7, end=10)])
        self.assertEqual(self.post("span_save", annotation=json.dumps(item)).status_code, 302)
        self.assertContains(self.post("span_save", annotation=json.dumps(item)), "изменились")
        exported = self.post("span_export", span_category="tag", example_ids=[self.row.pk])
        reviewed = json.loads(exported.content)
        self.assertEqual(reviewed["threat_spans"], item["threat_spans"])
        reviewed["span_annotation_status"] = "complete"
        preview = self.post("span_preview", file=SimpleUploadedFile("test.jsonl", json.dumps(reviewed).encode()))
        self.assertEqual(preview.context["preview"][0]["quotes"], ["Ёж", "кот"])
        ticket = preview.context["ticket"]
        self.assertEqual(batch([self.row], "tag")[0]["span_annotation_status"], "partial")
        self.assertEqual(self.post("span_import", ticket=ticket).status_code, 302)
        self.assertContains(self.post("span_import", ticket=ticket), "изменились")
        self.assertEqual(Audit.objects.filter(action="training_spans").count(), 2)
        updated = TrainingExample.objects.values().get(pk=self.row.pk)
        self.assertNotEqual(updated.pop("training_revision"), original.pop("training_revision"))
        self.assertEqual(updated, original)
        for readonly in ("1", "0"):
            page = self.client.get(self.url, {"tab": "examples", "spans": self.row.pk, "view_spans": readonly})
            self.assertContains(page, "<mark>Ёж</mark>")
            self.assertContains(page, "<mark>кот</mark>")
            self.assertEqual(b"data-span-review" in page.content, readonly == "0")
        latest = batch([self.row], "tag")[0]
        self.assertEqual(latest["span_annotation_status"], "complete")
        TrainingExample.objects.filter(pk=self.row.pk).update(labels=["NORMAL"])
        self.assertContains(self.post("span_save", annotation=json.dumps(latest)), "изменились")
        TrainingExample.objects.filter(pk=self.row.pk).delete()
        self.assertFalse(Setting.objects.filter(pk=key(self.row.pk, "tag")).exists())


@skipUnless(local.HAS_TRAINING, "Requires neural training image")
@skipUnless(settings.MICE_BROKER_URL == "memory://", "Run with MICE_BROKER_URL=memory://")
class WorkerTests(TransactionTestCase):
    def test_queue_and_continue(self):
        from celery.contrib.testing.worker import start_worker
        from mice.celery import app
        from pipeline.models import WorkItem
        from pipeline.tasks import execute
        from records.model_management import queue_training

        user = User.objects.create_user("trainer", role="admin", originals=True)
        category = Category.objects.create(pk="tag", name="Tag")
        rows = [TrainingExample(text=("red " if i % 2 else "blue ") + str(i),
                                labels=["tag" if i % 2 else "NORMAL"], group_sha=f"{i:064x}",
                                approved=True) for i in range(40)]
        TrainingExample.objects.bulk_create(rows)
        items = batch(rows[1::2], "tag")
        for item in items:
            item.update(span_annotation_status="partial", threat_spans=[dict(start=0, end=3)])
        with transaction.atomic():
            check(items, save=True, actor=user)

        def run(name, parent=None):
            queue_training(user, dict(name=name, category=category, dataset=None, engine="rubert-multitask",
                                      mode="finetune" if parent else "new", parent_model=parent, min_f1=.5))
            job = WorkItem.objects.get(kind="training.neural", payload__name=name)
            self.assertEqual(job.queue, "neural_training")
            execute.apply_async(args=[str(job.pk)], queue=job.queue, routing_key=job.queue)
            deadline = time.monotonic() + 90
            while job.status in ("PENDING", "RUNNING") and time.monotonic() < deadline:
                time.sleep(.2)
                job.refresh_from_db()
                if job.error:
                    break
            self.assertEqual(job.status, "DONE", job.error)
            return MLModel.objects.get(name=name, active=False)

        with tempfile.TemporaryDirectory() as root, patch("torch.cuda.is_available", return_value=False), \
                patch("app.ml_multitask_train._base_path", return_value=root):
            local.tiny_bert(root)
            with start_worker(app, pool="solo", queues=["neural_training"], perform_ping_check=False):
                parent = run("first")
                self.assertEqual(parent.metrics["head_mode"], "both")
                before = bytes(parent.artifact)
                Setting.objects.filter(key__startswith="training-spans:").delete()
                child = run("second", parent)
                self.assertEqual(child.metrics["head_mode"], "classification")
                parent.refresh_from_db()
                self.assertEqual(bytes(parent.artifact), before)
