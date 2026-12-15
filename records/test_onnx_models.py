"""Database/UI regression tests; heavy inference remains on the neural worker."""
from types import SimpleNamespace

from django.test import TestCase

from identity.models import User
from records.model_artifacts import register
from records.models import Category, InferenceArtifact, MLModel
from records.onnx_models import digest_rows, rule_options, select_backend


class OnnxSelectionTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_superuser("onnx-admin", "test-password-long", originals=True)
        self.category = Category.objects.create(id="onnx-test-category", name="ONNX test")
        self.model = MLModel.objects.create(name="ONNX test", engine="rubert",
            category=self.category, artifact=b"native-source", metrics={"threshold": .5}, active=True)

    def test_existing_model_remains_pytorch_and_cannot_select_missing_onnx(self):
        self.assertEqual(self.model.inference_config, {})
        with self.assertRaises(ValueError):
            select_backend(self.actor, self.model.pk, "onnx-fp32")
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config, {})

    def test_selection_preserves_source_and_can_revert(self):
        sha, size = register(b"derived")
        self.model.inference_config = {"backend": "pytorch", "onnx": {
            "source_sha256": self.model.artifact_sha256, "sha256": sha, "size": size,
            "validation": {"passed": True, "source_threshold": .5,
                           "rule_options_sha256": digest_rows(rule_options(self.model))}}}
        self.model.save(update_fields=["inference_config"])
        select_backend(self.actor, self.model.pk, "onnx-fp32")
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config["backend"], "onnx-fp32")
        self.assertEqual(bytes(self.model.artifact), b"native-source")
        self.assertTrue(self.model.active)
        self.assertEqual(self.model.engine, "rubert")
        select_backend(self.actor, self.model.pk, "pytorch")
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config["backend"], "pytorch")
        self.assertEqual(self.model.inference_config["onnx"]["sha256"], sha)
        InferenceArtifact.objects.filter(pk=sha).delete()
        with self.assertRaises(ValueError):
            select_backend(self.actor, self.model.pk, "onnx-fp32")
