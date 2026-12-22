from django.test import TestCase
from django.urls import reverse

from identity.models import User
from records.model_management import remove_examples, training_states
from records.models import MLDataset, MLModel, TrainingExample, TrainingExampleUse
from records.span_review import marked_parts


class ExampleHistoryTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("example-history-admin", role="admin", originals=True)
        self.model = MLModel.objects.create(name="new", artifact=b"m", metrics={"example_history_recorded": True})
        self.example = TrainingExample.objects.create(text="Synthetic example", labels=["NORMAL"], group_sha="a" * 64)

    def state(self):
        return training_states(TrainingExample.objects.filter(pk=self.example.pk), self.model.pk).get().training_state

    def test_revision_and_roles(self):
        self.assertEqual(self.state(), "new")
        use = TrainingExampleUse.objects.create(example=self.example, model=self.model,
                                                revision=self.example.training_revision, role="validation")
        self.assertEqual(self.state(), "evaluation")
        use.role = "train"
        use.save(update_fields=["role"])
        self.assertEqual(self.state(), "trained")
        TrainingExample.objects.filter(pk=self.example.pk).update(labels=["different"])
        self.assertEqual(self.state(), "changed")

    def test_model_filter_and_revision(self):
        other = MLModel.objects.create(name="other", artifact=b"x", metrics={"example_history_recorded": True})
        for model, role in [(self.model, "test"), (other, "train")]:
            TrainingExampleUse.objects.create(example=self.example, model=model,
                                              revision=self.example.training_revision, role=role)
        self.assertEqual(self.state(), "evaluation")
        self.assertEqual(training_states(TrainingExample.objects.all()).get().training_state, "trained")
        self.assertEqual(training_states(TrainingExample.objects.all(), "removed").get().training_state, "unknown")
        TrainingExample.objects.filter(pk=self.example.pk).update(approved=True)
        self.assertEqual(self.state(), "evaluation")
        TrainingExample.objects.filter(pk=self.example.pk).update(text="Changed text")
        self.assertEqual(self.state(), "changed")

    def test_bulk_delete_http(self):
        self.client.force_login(self.actor)
        session = self.client.session
        session["mice_access_version"] = self.actor.access_version
        session.save()
        url = reverse("models-page") + "?tab=examples&training_model=" + self.model.pk
        rows = [TrainingExample(text=str(i), labels=["NORMAL"], group_sha="b"*64) for i in range(50)]
        TrainingExample.objects.bulk_create(rows)
        ids = [row.pk for row in rows]
        for invalid in [ids + [self.example.pk], [self.example.pk, "missing"]]:
            self.client.post(url, {"action": "delete_examples", "example_ids": invalid})
            self.assertEqual(TrainingExample.objects.count(), 51)
        response = self.client.post(url, {"action": "delete_examples", "example_ids": ids})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertEqual(TrainingExample.objects.get().pk, self.example.pk)

    def test_legacy_is_not_guessed(self):
        model = MLModel.objects.create(name="legacy", artifact=b"m", metrics={})
        self.assertEqual(training_states(TrainingExample.objects.filter(pk=self.example.pk), model.pk).get().training_state, "unknown")

    def test_bulk_delete_updates_dataset(self):
        dataset = MLDataset.objects.create(name="test", example_count=1)
        self.example.dataset = dataset
        self.example.save(update_fields=["dataset"])
        remove_examples(self.actor, [self.example.pk])
        self.assertFalse(TrainingExample.objects.filter(pk=self.example.pk).exists())
        dataset.refresh_from_db()
        self.assertEqual(dataset.example_count, 0)
        self.assertTrue(MLModel.objects.filter(pk=self.model.pk).exists())

    def test_marked_parts_preserve_unicode_and_context(self):
        self.assertEqual(marked_parts("а😀бв", [{"start": 1, "end": 3}]), [
            {"text": "а", "marked": False}, {"text": "😀б", "marked": True}, {"text": "в", "marked": False},
        ])
