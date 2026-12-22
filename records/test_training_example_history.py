from django.test import TestCase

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
