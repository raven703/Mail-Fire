"""Local lifecycle and real offline continuation tests; never use production data."""
import hashlib
import io
import json
import pickle
import tempfile
import zipfile
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from identity.models import User
from records.model_management import TrainingForm, corpus, queue_training, train_job
from records.models import Audit, Category, MLDataset, MLModel, TrainingExample


def examples():
    return [{"text": ("Опасность угроза взрыва бомба " if i % 2 else "Безопасно обед встреча коллег ") + str(i),
             "labels": ["threat"] if i % 2 else ["NORMAL"]} for i in range(100)]


class TrainingStatusTests(SimpleTestCase):
    def test_header_uses_actual_status(self):
        for label in ("Включён", "Отключён", "Нет модели"):
            html = render_to_string("records/ml_base.html", {
                "ml_status": {"status_label": label, "published_count": 2}})
            self.assertIn(f"ML-анализ (конфигурация): {label}", html)
            self.assertIn("Активных моделей: 2", html)
            self.assertNotIn("ML-анализ выключен", html)

    @patch("records.templatetags.ml_display.ml_status")
    def test_header_fetches_status_on_other_ml_pages(self, status):
        status.return_value = {"status_label": "Включён", "published_count": 1}
        self.assertIn("Активных моделей: 1", render_to_string("records/ml_base.html"))
        status.assert_called_once()


class ModelFinetuningTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("trainer-version", role="admin", originals=True)
        self.category = Category.objects.create(pk="threat", name="Threat", mode="custom")
        self.parent = MLModel.objects.create(name="Published parent", engine="rubert", category=self.category,
            artifact=b"parent", metrics={}, active=True, eligible=True)
        self.dataset = MLDataset.objects.create(name="Original data", fingerprint="a" * 64)
        TrainingExample.objects.bulk_create([
            TrainingExample(text=row["text"], labels=row["labels"], approved=True,
                group_sha=hashlib.sha256(row["text"].encode()).hexdigest(), dataset=self.dataset)
            for row in examples()])
        self.added = TrainingExample.objects.create(text="Дополнительная угроза из письма", labels=["threat"],
            source="message", approved=True, group_sha="b" * 64)
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()

    def values(self, **overrides):
        data = {"mode": "finetune", "parent_model": self.parent, "name": "New version", "engine": "tfidf",
                "category": None, "dataset": self.dataset, "include_added": True, "min_f1": .7}
        return {**data, **overrides}

    def test_form_inherits_parent_engine_category_and_requires_parent(self):
        data = {"mode": "finetune", "parent_model": self.parent.pk, "name": "v2", "min_f1": .7}
        form = TrainingForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["engine"], "rubert")
        self.assertEqual(form.cleaned_data["category"], self.category)
        form = TrainingForm({**data, "parent_model": ""})
        self.assertFalse(form.is_valid())
        self.assertIn("parent_model", form.errors)
        for engine, category, valid in (("tfidf", "", True), ("rubert", "", False),
                                       ("rubert", self.category.pk, True), ("tfidf", self.category.pk, False)):
            form = TrainingForm({"mode": "new", "engine": engine, "category": category, "name": "v1", "min_f1": .7})
            self.assertEqual(form.is_valid(), valid, form.errors)

    def test_corpus_includes_added_but_not_unapproved_or_other_datasets(self):
        TrainingExample.objects.create(text="Not approved", labels=["threat"], group_sha="c" * 64)
        other = MLDataset.objects.create(name="Other dataset")
        TrainingExample.objects.create(text="Other approved text", labels=["threat"], approved=True,
                                       dataset=other, group_sha="d" * 64)
        self.assertEqual(len(corpus(self.dataset.pk)), 100)
        self.assertEqual(len(corpus(self.dataset.pk, True)), 101)
        self.assertEqual(len(corpus(None)), 102)
        self.assertIn({"text": self.added.text, "labels": self.added.labels}, corpus(self.dataset.pk, True))

    @patch("records.model_management.enqueue")
    def test_queue_binds_parent_and_data_then_worker_creates_inactive_version(self, enqueue):
        enqueue.return_value = SimpleNamespace(pk="queued")
        queue_training(self.user, self.values())
        self.assertEqual(enqueue.call_args.args[0], "training.neural")
        payload = enqueue.call_args.args[1]
        self.assertEqual(payload["engine"], "rubert")
        self.assertEqual(payload["parent_model_id"], self.parent.pk)
        job = SimpleNamespace(kind="training.neural", payload=payload, pk="test", token="token")
        from app.ml import group_hash
        keys = [group_hash(row["text"]) for row in examples()] + [group_hash(self.added.text)]
        splits = {"train": keys[:-2], "validation": keys[-2:-1], "test": keys[-1:]}
        train = Mock(return_value=(b"v2", {"test": {}, "split_group_hashes": splits}, True))
        with patch.dict("sys.modules", {"app.ml_engines": SimpleNamespace(train_binary=train)}), \
                patch("records.model_management.locked_current"), patch("records.model_management.finish"):
            train_job(job)
        self.assertEqual(train.call_args.kwargs["parent_artifact"], b"parent")
        self.assertEqual(len(train.call_args.args[0]), 101)
        new = MLModel.objects.get(name="New version")
        self.assertTrue(new.metrics["example_history_recorded"])
        self.assertEqual(new.example_uses.filter(role="train").count(), 99)
        self.assertEqual(new.example_uses.get(role="validation").example.text, examples()[-1]["text"])
        self.assertEqual(new.example_uses.get(role="test").example_id, self.added.pk)
        self.assertFalse(new.active)
        self.assertEqual(new.metrics["parent_model_id"], self.parent.pk)
        self.parent.refresh_from_db()
        self.assertTrue(self.parent.active)
        self.assertEqual(bytes(self.parent.artifact), b"parent")
        self.assertTrue(Audit.objects.filter(action="model_trained", target=new.pk).exists())
        self.parent.artifact = b"changed"
        self.parent.save()
        with self.assertRaisesMessage(ValueError, "Исходная модель"):
            train_job(job)

    @patch("records.model_management.enqueue")
    def test_multitask_history_tracks_duplicate_and_captured_revision(self, enqueue):
        from app.ml import group_hash
        from records.model_management import training_states

        self.parent.engine = "rubert-multitask"
        self.parent.save(update_fields=["engine"])
        duplicate = TrainingExample.objects.create(pk="zz", text=self.added.text, labels=self.added.labels,
                                                   approved=True, group_sha=self.added.group_sha)
        enqueue.return_value = SimpleNamespace(pk="queued")
        queue_training(self.user, self.values(head_mode="classification"))
        job = SimpleNamespace(kind="training.neural", payload=enqueue.call_args.args[1], pk="job", token="token")

        def train(rows, *args, **kwargs):
            keys = list(dict.fromkeys(group_hash(row["text"]) for row in rows))
            TrainingExample.objects.filter(pk=duplicate.pk).update(labels=["NORMAL"])
            splits = {"train": keys[2:], "validation": keys[:1], "test": keys[1:2]}
            return b"mock", {"split_group_hashes": splits}, True

        with patch.dict("sys.modules", {"app.ml_multitask_train": SimpleNamespace(train_multitask=train)}), \
                patch("records.model_management.locked_current"), patch("records.model_management.finish"):
            train_job(job)
        model = MLModel.objects.get(name="New version")
        self.assertEqual(model.example_uses.get(role="duplicate").example_id, self.added.pk)
        self.assertEqual(model.example_uses.get(example=duplicate).revision, duplicate.training_revision)
        states = training_states(TrainingExample.objects.all(), model.pk)
        self.assertEqual(states.get(pk=duplicate.pk).training_state, "changed")
        self.assertEqual(states.get(pk=self.added.pk).training_state, "duplicate")

    @patch("records.model_management.enqueue")
    def test_changed_corpus_rejected_and_new_mode_ignores_parent(self, enqueue):
        enqueue.return_value = SimpleNamespace(pk="queued")
        queue_training(self.user, self.values(mode="new", engine="tfidf"))
        payload = enqueue.call_args.args[1]
        self.assertIsNone(payload["parent_model_id"])
        self.assertEqual(enqueue.call_args.args[0], "training.model")
        self.added.approved = False
        self.added.save()
        with self.assertRaisesMessage(ValueError, "corpus changed"):
            train_job(SimpleNamespace(kind="training.model", payload=payload))

    def test_invalid_finetune_keeps_form_and_errors(self):
        from pipeline.models import WorkItem
        before = WorkItem.objects.count()
        response = self.client.post(reverse("models-page") + "?tab=training", {
            "action": "train", "mode": "finetune", "name": "Version",
            "parent_model": "", "min_f1": .7})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Выберите исходную модель")
        self.assertContains(response, 'data-training-options')
        self.assertEqual(WorkItem.objects.count(), before)

    def test_training_ui_and_permission_checks(self):
        url = reverse("models-page")
        response = self.client.get(url + "?tab=training")
        self.assertContains(response, "Обучить новую модель")
        self.assertContains(response, "Дообучить существующую")
        response = self.client.get(url + "?tab=training&new=1&mode=finetune&parent=" + self.parent.pk)
        self.assertContains(response, 'name="parent_model"')
        self.assertNotContains(response, 'name="engine"')
        self.assertContains(response, "Рабочая модель не заменяется")
        self.user.role = "analyst"
        self.user.save()
        self.assertEqual(self.client.post(url, {"action": "train", "mode": "finetune"}).status_code, 403)


@skipUnless(find_spec("sklearn"), "Requires local ML image")
class RealContinuationTests(SimpleTestCase):
    def test_tfidf_continues_saved_classifier_and_preserves_holdouts(self):
        from app.ml import group_hash, infer, train

        rows = examples()
        artifact, metrics, _ = train(rows, .5)
        extra = {"text": "Опасность угроза взрыва бомба дополнительный пример", "labels": ["threat"]}
        updated, updated_metrics, _ = train(rows + [extra], .5, parent_artifact=artifact, parent_metrics=metrics)
        original, new = pickle.loads(artifact), pickle.loads(updated)
        self.assertEqual(original["pipeline"].named_steps["tfidf"].vocabulary_, new["pipeline"].named_steps["tfidf"].vocabulary_)
        self.assertTrue(new["pipeline"].named_steps["classifier"].estimators_[0].warm_start)
        self.assertTrue(updated_metrics["continuation"])
        for split in ("validation", "test"):
            self.assertEqual(metrics["split_group_hashes"][split], updated_metrics["split_group_hashes"][split])
        self.assertIn(group_hash(extra["text"]), updated_metrics["split_group_hashes"]["train"])
        self.assertTrue(infer(updated, extra["text"]))
        with patch("app.ml.LogisticRegression.fit", side_effect=AssertionError("Holdouts must stay held out")):
            with self.assertRaises(ValueError):
                train([row for row in rows if group_hash(row["text"]) in metrics["split_group_hashes"]["train"]],
                      parent_artifact=artifact, parent_metrics=metrics)
        with self.assertRaisesMessage(ValueError, "категорий"):
            train(rows + [{**extra, "labels": ["new-label"]}], parent_artifact=artifact)

    def test_parent_archive_checks(self):
        from app.ml_engines import _extract_parent

        for name, manifest in (("../escape", {"engine": "rubert", "category": "threat", "format": 1}),
                               ("model/config.json", {"engine": "setfit", "category": "threat", "format": 1})):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
                archive.writestr(name, "{}")
            with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
                _extract_parent(output.getvalue(), "rubert", "threat", Path(folder))

    @skipUnless(find_spec("transformers"), "Requires local neural image")
    def test_real_rubert_continues_local_weights_without_base_checkpoint(self):
        import torch
        from transformers import BertConfig, BertForSequenceClassification, BertTokenizer

        from app.ml_engines import _bundle, _extract_parent, train_binary

        torch.set_num_threads(1)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "original"
            folder.mkdir()
            vocab = {token: i for i, token in enumerate([
                "[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "опасность", "угроза", "взрыва", "бомба",
                "безопасно", "обед", "встреча", "коллег"])}
            BertTokenizer(vocab=vocab).save_pretrained(folder)
            model = BertForSequenceClassification(BertConfig(vocab_size=len(vocab), hidden_size=16,
                num_hidden_layers=1, num_attention_heads=2, intermediate_size=24, num_labels=2))
            model.save_pretrained(folder)
            initial = model.bert.embeddings.word_embeddings.weight.detach().clone()
            parent = _bundle(folder, "rubert", "threat")
            with patch("app.ml_engines._base_path", side_effect=AssertionError("Must load parent weights")):
                artifact, metrics, _ = train_binary(examples(), "rubert", "threat", .5,
                    parent_artifact=parent, batch_size=4, max_steps=1)
            result = _extract_parent(artifact, "rubert", "threat", Path(tmp) / "result")
            updated = BertForSequenceClassification.from_pretrained(result, local_files_only=True)
            change = (updated.bert.embeddings.word_embeddings.weight.detach() - initial).abs().max().item()
            self.assertGreater(change, 0)
            self.assertLess(change, .001)
            self.assertTrue(metrics["continuation"])
            self.assertFalse(metrics["evaluation_history_known"])
            self.assertEqual(sum(metrics["split_sizes"].values()), 100)

    @skipUnless(find_spec("setfit"), "Requires local SetFit dependencies")
    def test_real_setfit_continues_saved_encoder(self):
        import torch
        from sentence_transformers import SentenceTransformer, models
        from setfit import SetFitModel
        from transformers import BertConfig, BertModel, BertTokenizer

        from app.ml_engines import _bundle, _extract_parent, train_binary

        torch.set_num_threads(1)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            base.mkdir()
            vocab = {token: i for i, token in enumerate([
                "[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "опасность", "угроза", "взрыва", "бомба",
                "безопасно", "обед", "встреча", "коллег"])}
            BertTokenizer(vocab=vocab).save_pretrained(base)
            BertModel(BertConfig(vocab_size=len(vocab), hidden_size=16, num_hidden_layers=1,
                num_attention_heads=2, intermediate_size=24)).save_pretrained(base)
            encoder = SentenceTransformer(modules=[models.Transformer(str(base)), models.Pooling(16)])
            parent_folder = Path(tmp) / "parent"
            from sklearn.linear_model import LogisticRegression

            rows = examples()
            head = LogisticRegression().fit(encoder.encode([row["text"] for row in rows]),
                                            [int("threat" in row["labels"]) for row in rows])
            SetFitModel(model_body=encoder, model_head=head, labels=["negative", "positive"]).save_pretrained(parent_folder)
            parent = _bundle(parent_folder, "setfit", "threat")
            initial = encoder[0].auto_model.embeddings.word_embeddings.weight.detach().clone()
            with patch("app.ml_engines._base_path", side_effect=AssertionError("Must load parent encoder")):
                artifact, metrics, _ = train_binary(examples(), "setfit", "threat", .5,
                    parent_artifact=parent, batch_size=4, max_steps=2)
            result = _extract_parent(artifact, "setfit", "threat", Path(tmp) / "result")
            updated = SetFitModel.from_pretrained(result, device="cpu", local_files_only=True)
            change = (updated.model_body[0].auto_model.embeddings.word_embeddings.weight.detach() - initial).abs().max().item()
            self.assertGreater(change, 0)
            self.assertLess(change, .001)
            self.assertTrue(metrics["continuation"])