"""Database/UI regression tests; heavy inference remains on the neural worker."""
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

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


    def test_automatic_examples_include_approved_training_and_standalone(self):
        from records.models import TrainingExample, MLDataset
        from records.onnx_models import validation_rows, sample_warnings, queue_export
        dataset = MLDataset.objects.create(name="Training")
        TrainingExample.objects.create(dataset=dataset, text="Положительный пример для проверки.",
            labels=[self.category.pk], approved=True, group_sha="a"*64)
        TrainingExample.objects.create(text="Отрицательный пример для проверки.",
            labels=["NORMAL"], approved=True, group_sha="b"*64)
        TrainingExample.objects.create(text="Неподтверждённый пример.",
            labels=[self.category.pk], approved=False, group_sha="c"*64)
        rows = validation_rows(self.model)
        self.assertEqual(sorted(row[2] for row in rows), [0, 1])
        self.assertTrue(sample_warnings(rows))
        job = queue_export(self.actor, self.model.pk)
        self.assertIsNone(job.payload["dataset_id"])

    def test_no_examples_warn_but_allow_technical_artifact_after_acknowledgement(self):
        from records.onnx_models import validation_rows, sample_warnings, compare
        self.assertEqual(validation_rows(self.model), [])
        report = compare(None, None, [], self.model, rule_options(self.model))
        self.assertFalse(report["passed"])
        self.assertIsNone(report["onnx"])
        sha, size = register(b"technically verified derived")
        report.update(technical_passed=True, warnings=sample_warnings([]),
                      source_threshold=.5, rule_options_sha256=digest_rows(rule_options(self.model)))
        self.model.inference_config = {"backend": "pytorch", "onnx": {
            "source_sha256": self.model.artifact_sha256, "sha256": sha,
            "size": size, "validation": report}}
        self.model.save(update_fields=["inference_config"])
        with self.assertRaisesMessage(ValueError, "Подтвердите"):
            select_backend(self.actor, self.model.pk, "onnx-fp32")
        select_backend(self.actor, self.model.pk, "onnx-fp32", acknowledge=True)
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config["backend"], "onnx-fp32")
        select_backend(self.actor, self.model.pk, "pytorch")
        report["technical_passed"] = False
        self.model.refresh_from_db()
        config = self.model.inference_config
        config["onnx"]["validation"] = report
        self.model.inference_config = config
        self.model.save(update_fields=["inference_config"])
        with self.assertRaises(ValueError):
            select_backend(self.actor, self.model.pk, "onnx-fp32", acknowledge=True)

    def test_horizon_automatic_warning_requires_confirmation(self):
        from unittest.mock import patch
        from records.onnx_horizon import validate_selection
        current = {"onnx_validation": {"technical_passed": True, "passed": False,
            "source_sha256": "a"*64, "rule_hashes": {}, "warnings": ["Нет примеров"]}}
        with patch("records.onnx_horizon.configurations", return_value=([], {})):
            with self.assertRaisesMessage(ValueError, "Подтвердите"):
                validate_selection("cpu", "onnx-fp32", current)
            validate_selection("cpu", "onnx-fp32", current, acknowledge=True)
            with self.assertRaises(ValueError):
                validate_selection("cuda", "onnx-fp32", current, acknowledge=True)

    def test_corrupt_artifact_cannot_be_acknowledged(self):
        sha, size = register(b"derived")
        self.model.inference_config = {"backend": "pytorch", "onnx": {
            "source_sha256": self.model.artifact_sha256, "sha256": sha, "size": size,
            "validation": {"technical_passed": True, "warnings": ["Нет примеров"]}}}
        self.model.save(update_fields=["inference_config"])
        InferenceArtifact.objects.filter(pk=sha).update(data=b"corrupt")
        with self.assertRaisesMessage(ValueError, "Контрольная сумма"):
            select_backend(self.actor, self.model.pk, "onnx-fp32", acknowledge=True)
        InferenceArtifact.objects.filter(pk=sha).update(data=b"short")
        with self.assertRaisesMessage(ValueError, "Размер"):
            select_backend(self.actor, self.model.pk, "onnx-fp32", acknowledge=True)
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config["backend"], "pytorch")


class OnnxComparisonCoverageTests(SimpleTestCase):
    def setUp(self):
        self.model = SimpleNamespace(engine="rubert-multitask", category_id="test", metrics={"threshold": .5})
        self.rows = [("a", "long", 0), ("b", "short", 1)]
        self.source, self.target = object(), object()
        self.options = [None, None]
        self.result = {"confidence": .8, "matched": True, "coverage": "complete"}

    def compare(self, predict):
        from unittest.mock import patch
        from records.onnx_models import compare
        with patch("records.onnx_models._predict", side_effect=predict), \
                patch("records.onnx_models._metrics", return_value={"f1": 1.0}):
            return compare(self.source, self.target, self.rows, self.model, self.options)

    def test_source_limit_skips_example_and_continues(self):
        def predict(loaded, text, *args):
            if text == "long":
                self.assertIs(loaded, self.source)
                raise ValueError("Incomplete multi-task analysis: window limit exceeded")
            return self.result
        report = self.compare(predict)
        self.assertFalse(report["passed"])
        self.assertEqual(report["selected_examples"], 2)
        self.assertEqual(report["examples"], 1)
        self.assertEqual(report["skipped_examples"], 1)
        self.assertEqual(report["skipped_comparisons"], 2)
        self.assertEqual((report["positive"], report["negative"]), (1, 0))

    def test_all_source_examples_skipped(self):
        def predict(*args):
            raise ValueError("Incomplete multi-task analysis: window limit exceeded")
        report = self.compare(predict)
        self.assertFalse(report["passed"])
        self.assertEqual(report["examples"], 0)
        self.assertEqual(report["skipped_examples"], 2)
        self.assertIsNone(report["onnx"])

    def test_target_coverage_failure_is_fatal(self):
        def predict(loaded, *args):
            if loaded is self.target:
                raise ValueError("Incomplete multi-task analysis: window limit exceeded")
            return self.result
        with self.assertRaisesMessage(ValueError, "window limit exceeded"):
            self.compare(predict)

    def test_unrelated_value_error_is_fatal_and_private_detail_is_redacted(self):
        from records.onnx_models import export_error_detail
        def predict(*args):
            raise ValueError("private sample contents")
        with self.assertRaisesMessage(ValueError, "private sample contents"):
            self.compare(predict)
        self.assertEqual(export_error_detail(ValueError("private sample contents"), []), "ValueError")
        self.assertIn("Invalid source threshold", export_error_detail(ValueError("Invalid source threshold"), []))
