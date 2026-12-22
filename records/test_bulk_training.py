import hashlib

from django.test import TestCase
from django.urls import reverse
from django.template.loader import get_template

from identity.models import User
from records.bulk_training import apply_selection
from records.model_management import selected_examples
from records.models import Blob, Category, Content, MLDataset, Message, TrainingExample
from pipeline.models import WorkItem


class BulkTrainingTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("bulk-admin", role="admin", originals=True)
        self.client.force_login(self.actor)
        session = self.client.session
        session["mice_access_version"] = self.actor.access_version
        session.save()
        Category.objects.get_or_create(pk="NORMAL", defaults={"name": "Безопасный материал", "mode": "label"})
        self.category = Category.objects.create(pk="bulk-category", name="Bulk category", mode="custom")

    def mail(self, index, status="ANALYZED"):
        text = f"Уникальное рабочее письмо номер {index}."
        sha = hashlib.sha256(text.encode()).hexdigest()
        blob = Blob.objects.create(sha=sha, data=text.encode(), size=len(text.encode()))
        content = Content.objects.create(normalized_sha=sha, text=text)
        return Message.objects.create(original_sha_ref=blob, content=content, format="eml", status=status)

    def test_select_100_filtered_mails_create_dataset_and_open_training(self):
        for index in range(100):
            self.mail(index)
        self.mail(101, "PENDING")
        url = reverse("bulk-training", args=["messages"])
        # Synthetic messages have no completed policy evaluation.
        response = self.client.post(url + "?status=UNKNOWN&range=24", {"scope": "filtered"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_count"], 100)
        self.assertContains(response, "Безопасный материал")
        token = response.context["selection"]
        values = {"selection": token, "action": "train", "label_mode": "replace", "labels": ["NORMAL"],
                  "approval": "approve", "destination": "new", "name": "100 approved", "purpose": "training"}
        response = self.client.post(url, values)
        self.assertEqual(response.status_code, 302)
        dataset = MLDataset.objects.get(name="100 approved")
        self.assertEqual(dataset.example_count, 100)
        self.assertEqual(dataset.status, "READY")
        self.assertEqual(TrainingExample.objects.filter(dataset=dataset, approved=True, labels=["NORMAL"]).count(), 100)
        self.assertEqual(TrainingExample.objects.filter(dataset=dataset, source_message__isnull=False).count(), 100)
        self.assertIn("dataset=" + dataset.pk, response["Location"])
        training = self.client.get(response["Location"])
        self.assertEqual(training.context["train_form"].initial["dataset"], dataset.pk)
        self.assertFalse(training.context["train_form"].initial["include_added"])
        self.assertFalse(WorkItem.objects.filter(kind__startswith="training.").exists())
        self.assertEqual(self.client.post(url, values).status_code, 400)
        self.assertEqual(MLDataset.objects.filter(name="100 approved").count(), 1)

    def test_bulk_review_move_and_control_excluded_from_training(self):
        previous = MLDataset.objects.create(name="Previous", example_count=2, status="REVIEW")
        samples = [TrainingExample.objects.create(dataset=previous, text=f"Distinct example number {i}",
            labels=[self.category.pk], group_sha=str(i)*64) for i in (1, 2)]
        values = {"label_mode": "keep", "labels": [], "approval": "approve",
                  "destination": "new", "name": "Independent control", "purpose": "quality"}
        target, stats = apply_selection(self.actor, "dataset", [x.pk for x in samples], values, dataset_id=previous.pk)
        previous.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(previous.example_count, 0)
        self.assertEqual(target.example_count, 2)
        self.assertEqual(target.status, "READY")
        self.assertEqual(stats["updated"], 2)
        self.assertFalse(selected_examples(None).filter(pk__in=[x.pk for x in samples]).exists())
        self.assertFalse(selected_examples(target.pk).exists())
        self.assertEqual(TrainingExample.objects.filter(dataset=target, approved=True).count(), 2)

    def test_approval_and_labels_do_not_change_source_mail_or_duplicate(self):
        message = self.mail(5)
        values = {"label_mode": "replace", "labels": ["NORMAL"], "approval": "approve", "destination": "keep"}
        _, report = apply_selection(self.actor, "messages", [message.pk], values)
        self.assertEqual(report["created"], 1)
        with self.assertRaises(ValueError):
            apply_selection(self.actor, "messages", [message.pk], values)
        message.refresh_from_db()
        self.assertEqual(message.status, "ANALYZED")
        self.assertEqual(TrainingExample.objects.count(), 1)
        with self.assertRaises(ValueError):
            apply_selection(self.actor, "messages", [message.pk],
                            {**values, "labels": ["NORMAL", self.category.pk]})

    def test_signed_selection_is_actor_bound(self):
        message = self.mail(42)
        url = reverse("bulk-training", args=["messages"])
        response = self.client.post(url, {"scope": "selected", "message_ids": [message.pk]})
        token = response.context["selection"]
        other = User.objects.create_user("bulk-other", role="admin", originals=True)
        self.client.force_login(other)
        session = self.client.session
        session["mice_access_version"] = other.access_version
        session.save()
        self.assertEqual(self.client.post(url, {"selection": token, "action": "apply"}).status_code, 400)
        self.assertFalse(TrainingExample.objects.exists())

    def test_messages_offer_only_explicit_training_selection(self):
        self.mail(43)
        response = self.client.get(reverse("messages-page") + "?view=messages")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Добавить выбранные в обучающие примеры")
        self.assertNotContains(response, "Разметить все письма по фильтру")
        self.assertContains(response, 'data-bulk-training-selected')

    def test_templates_compile(self):
        for name in ("records/bulk_training.html", "records/messages.html", "records/models.html", "records/datasets.html"):
            get_template(name)

    def test_existing_dataset_unapprove_and_technical_not_trainable(self):
        target = MLDataset.objects.create(name="Technical", purpose="technical")
        sample = TrainingExample.objects.create(text="Previously approved text", labels=["NORMAL"],
            approved=True, reviewed_by_ref_id=self.actor.pk, group_sha="d"*64)
        values = {"label_mode": "keep", "approval": "unapprove", "destination": "existing",
                  "target_dataset": target}
        apply_selection(self.actor, "examples", [sample.pk], values)
        sample.refresh_from_db()
        self.assertFalse(sample.approved)
        self.assertIsNone(sample.reviewed_by_ref_id)
        self.assertEqual(sample.dataset_id, target.pk)
        TrainingExample.objects.filter(pk=sample.pk).update(approved=True)
        self.assertFalse(selected_examples(None).filter(pk=sample.pk).exists())
        with self.assertRaises(ValueError):
            apply_selection(self.actor, "examples", [sample.pk], values, go_training=True)

    def test_unavailable_oversized_and_duplicate_text_are_skipped(self):
        good = self.mail(301)
        duplicate = self.mail(302)
        Content.objects.filter(pk=duplicate.content_id).update(text=good.content.text)
        missing = self.mail(303)
        Message.objects.filter(pk=missing.pk).update(content=None)
        oversized = self.mail(304)
        Content.objects.filter(pk=oversized.content_id).update(text="x"*100001)
        _, stats = apply_selection(self.actor, "messages", [good.pk, duplicate.pk, missing.pk, oversized.pk],
            {"label_mode": "replace", "labels": ["NORMAL"], "approval": "approve", "destination": "keep"})
        self.assertEqual((stats["created"], stats["duplicates"], stats["unavailable"], stats["oversized"]), (1, 1, 1, 1))

    def test_bulk_requires_originals_and_investigation(self):
        message = self.mail(401)
        self.actor.originals = False
        self.actor.save()
        with self.assertRaises(PermissionError):
            apply_selection(self.actor, "messages", [message.pk], {})
        response = self.client.post(reverse("bulk-training", args=["messages"]),
                                    {"scope": "selected", "message_ids": [message.pk]})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TrainingExample.objects.exists())

    def test_finetune_opens_selected_dataset_without_starting_job(self):
        message = self.mail(501)
        url = reverse("bulk-training", args=["messages"])
        response = self.client.post(url, {"scope": "selected", "message_ids": [message.pk]})
        response = self.client.post(url, {"selection": response.context["selection"], "action": "finetune",
            "label_mode": "replace", "labels": ["NORMAL"], "approval": "approve", "destination": "new",
            "name": "Finetune selection", "purpose": "training"})
        self.assertEqual(response.status_code, 302)
        form = self.client.get(response["Location"]).context["train_form"]
        self.assertEqual(form.initial["mode"], "finetune")
        self.assertEqual(form.initial["dataset"], MLDataset.objects.get(name="Finetune selection").pk)
        self.assertFalse(form.initial["include_added"])
        self.assertFalse(WorkItem.objects.filter(kind__startswith="training.").exists())
