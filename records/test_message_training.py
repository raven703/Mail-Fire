"""Message labeling, permissions and real supervised training on isolated test data."""
import hashlib
from datetime import timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from identity.models import User
from records.message_training import save_message_example
from records.model_management import corpus, queue_training, snapshot_hash, train_job
from records.models import Attachment, Audit, Blob, Category, Content, Incident, MailEvent, Message, MLModel, TrainingExample


class MessageTrainingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("trainer", role="admin", originals=True)
        self.category = Category.objects.create(pk="test-threat", name="Test threat", mode="custom")
        Category.objects.get_or_create(pk="NORMAL", defaults={"name": "Безопасный материал", "mode": "label"})
        blob = Blob.objects.create(sha="a" * 64, data=b"test message", size=12)
        content = Content.objects.create(normalized_sha="b" * 64, text="В самолёте заложено взрывчатое устройство.")
        self.message = Message.objects.create(original_sha_ref=blob, format="eml", content=content, status="ANALYZED")
        self.url = reverse("message-detail", args=[self.message.pk])
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()

    def submit(self, **overrides):
        values = {"action": "training_example", "labels": [self.category.pk], "approved": "on"}
        values.update(overrides)
        return self.client.post(self.url, values)

    def test_button_and_dialog_follow_existing_style(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'class="action-button" href="?training=1"')
        self.assertContains(response, "Добавить в обучающие примеры")
        response = self.client.get(self.url + "?training=1")
        self.assertContains(response, 'class="editor-dialog editor-dialog-wide"')
        self.assertContains(response, 'name="action" value="training_example"')
        self.assertContains(response, "Использовать для обучения")
        self.assertTrue(response.context["training_form"]["approved"].value())

    def test_reader_shows_headers_and_linked_incident_action(self):
        self.message.subject = "Reader subject"
        self.message.sender = "reader@example.test"
        self.message.headers = {"Date": "Fri, 04 Dec 2026 17:30:00 +0300",
                                "To": "receiver@example.test",
                                "Cc": "copy@example.test"}
        self.message.save()
        response = self.client.get(self.url)
        self.assertContains(response, "Связанные инциденты (0)")
        self.assertContains(response, "message_id=" + self.message.pk)
        self.assertContains(response, "04.12.2026 17:30:00 (UTC+03:00)")
        self.assertContains(response, "receiver@example.test")
        self.assertContains(response, '<dt>Получено:</dt>')
        self.assertContains(response, 'class="message-reader"')
        reader = response.content.decode().split('<article class="message-reader"', 1)[1].split('</article>', 1)[0]
        self.assertNotIn("copy@example.test", reader)
        self.assertNotIn("<dt>Копия</dt>", reader)
        self.assertContains(response, "copy@example.test")  # Still available in original headers.
        self.assertIn('Тема: Reader subject</h2>', reader)
        self.assertNotIn('Текст письма</h3>', reader)
        self.assertEqual(reader.count('class="message-reader-field message-reader-address"'), 2)
        self.assertLess(reader.index("<dt>От:</dt>"), reader.index("<dt>Кому:</dt>"))
        self.assertLess(reader.index("<dt>Кому:</dt>"), reader.index("<dt>Отправлено:</dt>"))
        self.assertLess(reader.index("<dt>Отправлено:</dt>"), reader.index("<dt>Получено:</dt>"))

    def test_reader_preserves_originals_permission(self):
        self.message.headers = {"From": "private-reader@example.test",
                                "Date": "Fri, 04 Dec 2026 17:30:00 +0300"}
        self.message.save()
        self.user.originals = False
        self.user.save()
        response = self.client.get(self.url)
        self.assertNotContains(response, "private-reader@example.test")
        self.assertNotContains(response, "04.12.2026 17:30:00")
        self.assertNotContains(response, 'class="message-reader"')
        self.assertContains(response, "Связанные инциденты (0)")

    def test_reader_limits_to_preview_but_keeps_full_recipient_tab(self):
        addresses = [f"recipient{index}@example.test" for index in range(100)]
        self.message.recipients = addresses
        self.message.headers = {"To": ", ".join(addresses)}
        self.message.save()
        response = self.client.get(self.url)
        html = response.content.decode()
        reader = html.split('<article class="message-reader"', 1)[1].split('</article>', 1)[0]
        self.assertIn("recipient0@example.test; recipient1@example.test; (+98)", reader)
        self.assertNotIn("recipient2@example.test", reader)
        recipient_tab = html.split('id="message-recipients"', 1)[1].split('</section>', 1)[0]
        for address in addresses:
            self.assertIn(address, recipient_tab)
        self.message.refresh_from_db()
        self.assertEqual(self.message.recipients, addresses)
        self.assertEqual(self.message.headers["To"], ", ".join(addresses))

    def test_reader_attachments_and_escaped_body_follow_reference_layout(self):
        self.message.subject = '<script>alert("subject")</script>'
        self.message.save()
        body = 'Добрый день!\n\n<script>alert("body")</script>'
        combined = body + '\nATTACHMENT EXTRACT'
        self.message.content.text = combined
        self.message.content.analysis = {"semantic_body_length": len(body)}
        self.message.content.save()
        Attachment.objects.create(message=self.message, blob_sha_ref=self.message.original_sha_ref,
                                  name="Договор.pdf", mime="application/pdf", status="READY",
                                  text="ATTACHMENT EXTRACT")
        response = self.client.get(self.url)
        reader = response.content.decode().split('<article class="message-reader"', 1)[1].split('</article>', 1)[0]
        self.assertIn('Тема: &lt;script&gt;', reader)
        self.assertIn('<dt>Вложения:</dt>', reader)
        self.assertIn('Договор.pdf</li>', reader)
        self.assertIn('Добрый день!\n\n&lt;script&gt;', reader)
        self.assertNotIn('<script>', reader)
        self.assertNotIn("ATTACHMENT EXTRACT", reader)
        self.message.content.refresh_from_db()
        self.assertEqual(self.message.content.text, combined)
        self.assertLess(reader.index('message-reader-subject'), reader.index('message-reader-headers'))
        self.assertLess(reader.index('<dt>Вложения:</dt>'), reader.index('mail-text message-reader-body'))

    def test_legal_hold_toolbar_posts_reason_and_audits(self):
        response = self.client.get(self.url)
        html = response.content.decode()
        self.assertLess(html.index("Скачать оригинал"), html.index('data-page-help="message-hold-dialog"'))
        response = self.client.post(reverse("message-hold", args=[self.message.pk]),
                                    {"enabled": "true", "reason": "Проверка дела"})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.message.refresh_from_db()
        self.assertTrue(self.message.legal_hold)
        self.assertEqual(Audit.objects.get(action="legal_hold", target=self.message.pk).details,
                         {"enabled": True, "reason": "Проверка дела"})

    def test_linked_incident_scope_ignores_global_period_and_default_open_status(self):
        old = timezone.now() - timedelta(days=40)
        event = MailEvent.objects.create(message=self.message, source="smtp", source_key="reader-event")
        related = Incident.objects.create(message=self.message, event=event, status="CLOSED",
                                          findings=[], created_at=old)
        other_blob = Blob.objects.create(sha="c" * 64, data=b"other", size=5)
        other_message = Message.objects.create(original_sha_ref=other_blob, format="eml")
        other_event = MailEvent.objects.create(message=other_message, source="smtp", source_key="other-event")
        Incident.objects.create(message=other_message, event=other_event, status="NEW", findings=[])
        response = self.client.get(reverse("incidents-page"), {"message_id": self.message.pk, "range": "24"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row.pk for row in response.context["page"]], [related.pk])

    def test_post_saves_reviewed_labels_without_incident_or_policy_evaluation(self):
        with patch("records.workspace.request_evaluation") as evaluate:
            response = self.submit()
        self.assertRedirects(response, reverse("messages-page"))
        evaluate.assert_not_called()
        example = TrainingExample.objects.get()
        self.assertEqual(example.text, self.message.content.text)
        self.assertEqual(example.labels, [self.category.pk])
        self.assertTrue(example.approved)
        self.assertEqual(example.reviewed_by_ref_id, self.user.pk)
        self.assertEqual(example.source, "message")
        self.assertEqual(Incident.objects.count(), 0)
        self.assertTrue(Audit.objects.filter(action="ml_label_from_message", target=self.message.pk).exists())
        page = self.client.get(reverse("models-page") + "?tab=examples")
        self.assertContains(page, "Из письма")
        self.assertContains(page, 'href="' + reverse("message-detail", args=[self.message.pk]) + '"')
        self.assertContains(page, 'data-action-tooltip="Перейти к оригиналу письма"')

    def test_duplicate_is_rejected(self):
        self.submit()
        response = self.submit()
        self.assertContains(response, "Такой текст уже есть", status_code=400)
        self.assertEqual(TrainingExample.objects.count(), 1)

    def test_invalid_and_mixed_safe_labels_are_rejected(self):
        for labels in (["missing"], ["NORMAL", self.category.pk], []):
            with self.subTest(labels=labels):
                self.assertEqual(self.submit(labels=labels).status_code, 400)
        self.assertEqual(TrainingExample.objects.count(), 0)

    def test_unreviewed_sample_is_excluded_from_training(self):
        self.submit(approved="")
        self.assertFalse(TrainingExample.objects.get().approved)
        with self.assertRaisesMessage(ValueError, "30–10000"):
            corpus(None)

    def test_confirm_existing_message_example_and_filter(self):
        self.submit(approved="")
        row = TrainingExample.objects.get()
        url = reverse("models-page") + "?tab=examples&approval=pending&source=message"
        response = self.client.get(url)
        self.assertEqual(response.context["example_counts"]["pending"], 1)
        self.assertContains(response, "Ожидает подтверждения")
        self.assertContains(response, "Изменить разметку")
        response = self.client.post(url, {"action": "approve_examples", "example_ids": [row.pk]})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertTrue(row.approved)
        self.assertEqual(row.reviewed_by_ref_id, self.user.pk)
        self.assertTrue(Audit.objects.filter(action="ml_example_review", target=row.pk).exists())
        self.assertEqual(self.client.get(url).context["example_counts"]["total"], 0)

    def test_mixed_selection_admits_and_excludes_without_revalidating_unchanged_examples(self):
        self.submit()
        approved = TrainingExample.objects.get()
        approved.labels = ["archived-label"]
        approved.save(update_fields=["labels"])
        pending = TrainingExample.objects.create(text="Synthetic pending content", group_sha="c" * 64,
            labels=[self.category.pk], source="manual", approved=False)
        url = reverse("models-page") + "?tab=examples"
        response = self.client.get(url)
        self.assertTrue(response.context["selectable_examples"])
        for row, state in ((approved, "approved"), (pending, "pending")):
            self.assertContains(response, f'name="example_ids" value="{row.pk}" data-example-state="{state}"')
        self.assertContains(response, "Исключить из обучения")

        selection = [approved.pk, pending.pk]
        response = self.client.post(url, {"action": "approve_examples", "example_ids": selection})
        self.assertEqual(response.status_code, 302)
        pending.refresh_from_db()
        self.assertTrue(pending.approved)
        self.assertTrue(Audit.objects.filter(action="ml_example_review", target=pending.pk,
            details={"approved": True, "bulk": True}).exists())
        self.assertFalse(Audit.objects.filter(action="ml_example_review", target=approved.pk,
            details={"approved": True, "bulk": True}).exists())

        response = self.client.post(url, {"action": "unapprove_examples", "example_ids": selection})
        self.assertEqual(response.status_code, 302)
        for row, labels in ((approved, ["archived-label"]), (pending, [self.category.pk])):
            row.refresh_from_db()
            self.assertFalse(row.approved)
            self.assertIsNone(row.reviewed_by_ref_id)
            self.assertEqual(row.labels, labels)
            self.assertTrue(Audit.objects.filter(action="ml_example_review", target=row.pk,
                details={"approved": False, "bulk": True}).exists())

    def test_edit_existing_example_and_unapprove(self):
        self.submit()
        row = TrainingExample.objects.get()
        url = reverse("models-page") + "?tab=examples"
        response = self.client.get(url + "&edit=" + row.pk)
        self.assertContains(response, "Проверить разметку примера")
        response = self.client.post(url, {"action": "review_example", "example_id": row.pk,
                                         "labels": ["NORMAL"]})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.labels, ["NORMAL"])
        self.assertFalse(row.approved)
        self.assertIsNone(row.reviewed_by_ref_id)

    def test_approval_requires_originals_and_does_not_change_imports(self):
        from records.models import MLDataset
        self.submit(approved="")
        row = TrainingExample.objects.get()
        dataset = MLDataset.objects.create(name="Review dataset", version=1, fingerprint="f"*64)
        imported = TrainingExample.objects.create(dataset=dataset, source="import",
            text="Synthetic imported content", group_sha="c"*64, labels=["NORMAL"], approved=False)
        url = reverse("models-page") + "?tab=examples"
        response = self.client.post(url, {"action": "approve_examples", "example_ids": [row.pk, imported.pk]})
        self.assertEqual(response.status_code, 400)
        row.refresh_from_db()
        imported.refresh_from_db()
        self.assertFalse(row.approved)
        self.assertFalse(imported.approved)
        self.user.originals = False
        self.user.save()
        self.assertEqual(self.client.post(url, {"action": "approve_examples", "example_ids": [row.pk]}).status_code, 403)

    def test_preview_counts_selected_category_without_training_job(self):
        from pipeline.models import WorkItem
        self.submit()
        TrainingExample.objects.create(text="Synthetic safe material", labels=["NORMAL"],
                                       approved=True, group_sha="c"*64)
        TrainingExample.objects.create(text="Pending material", labels=["NORMAL"],
                                       approved=False, group_sha="d"*64)
        response = self.client.post(reverse("models-page") + "?tab=training&new=1",
            {"action": "preview_training", "mode": "new", "engine": "rubert",
             "category": self.category.pk, "include_added": "on"})
        self.assertEqual(response.status_code, 200)
        stats = response.context["preview_stats"]
        self.assertEqual((stats["approved"], stats["pending"], stats["positive"], stats["negative"]), (2, 1, 1, 1))
        self.assertFalse(WorkItem.objects.filter(kind="training.neural").exists())

    def test_safe_example(self):
        self.assertEqual(self.submit(labels=["NORMAL"]).status_code, 302)
        self.assertEqual(TrainingExample.objects.get().labels, ["NORMAL"])

    def test_no_originals_and_observers_cannot_label(self):
        for role, originals in (("analyst", False), ("observer", True)):
            self.user.role, self.user.originals = role, originals
            self.user.save()
            response = self.client.get(self.url)
            self.assertNotContains(response, "Добавить в обучающие примеры")
            self.assertEqual(self.submit().status_code, 403)
        self.assertEqual(TrainingExample.objects.count(), 0)

    def test_missing_and_oversized_text_are_rejected(self):
        self.message.content.text = ""
        self.message.content.save()
        self.assertNotContains(self.client.get(self.url), "Добавить в обучающие примеры")
        self.assertEqual(self.submit().status_code, 400)
        self.message.content.text = "я" * 100001
        self.message.content.save()
        self.assertContains(self.submit(), "Текст превышает лимит", status_code=400)
        self.assertEqual(TrainingExample.objects.count(), 0)

    def test_service_checks_permissions_and_label_invariants(self):
        actor = SimpleNamespace(has_perm=lambda _: False)
        with self.assertRaises(PermissionError):
            save_message_example(actor, self.message.pk, [self.category.pk])
        for labels in ([], ["NORMAL", self.category.pk], ["missing"]):
            with self.assertRaises(ValueError):
                save_message_example(self.user, self.message.pk, labels)

    @skipUnless(find_spec("sklearn"), "Requires the training/neural image with scikit-learn")
    def test_reviewed_message_enters_real_training_and_creates_inactive_model(self):
        self.submit()
        for i in range(100):
            text = ("Опасность угроза взрыв заложена бомба самолёт " if i % 2 else
                    "Безопасно обычный обед расписание встреча коллеги ") + str(i)
            TrainingExample.objects.create(text=text, labels=[self.category.pk] if i % 2 else ["NORMAL"],
                approved=True, group_sha=hashlib.sha256(text.encode()).hexdigest())
        rows = corpus(None)
        self.assertIn({"text": self.message.content.text, "labels": [self.category.pk]}, rows)
        with patch("records.model_management.enqueue") as enqueue:
            enqueue.return_value = SimpleNamespace(pk="queued-test")
            queue_training(self.user, {"name": "Message smoke", "engine": "tfidf", "dataset": None,
                                      "category": None, "min_f1": .5})
            self.assertEqual(enqueue.call_args.args[0], "training.model")
            payload = enqueue.call_args.args[1]
        self.assertEqual(payload["snapshot_sha"], snapshot_hash(rows))
        job = SimpleNamespace(kind="training.model", payload=payload, pk="test-job", token="test-token")
        with patch("records.model_management.locked_current"), patch("records.model_management.finish") as finish:
            train_job(job)
        model = MLModel.objects.get(name="Message smoke")
        self.assertGreater(len(model.artifact), 0)
        self.assertFalse(model.active)
        self.assertIn(self.category.pk, model.metrics["labels"])
        self.assertIn("test", model.metrics)
        finish.assert_called_once()
        from app.ml import infer
        self.assertTrue(infer(bytes(model.artifact), self.message.content.text))
