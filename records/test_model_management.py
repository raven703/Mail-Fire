import hashlib
from types import SimpleNamespace

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from records.llm_configuration import LLMForm
from records.model_management import models, snapshot_hash


class ModelManagementTests(SimpleTestCase):
    def test_snapshot_matches_original_contract(self):
        rows = [{"text": "  Example   TEXT ", "labels": ["B", "A"]}]
        group = hashlib.sha256(b"example text").hexdigest()
        self.assertEqual(snapshot_hash(rows), hashlib.sha256((group + ":A,B").encode()).hexdigest())
        self.assertEqual(snapshot_hash(rows), snapshot_hash(list(reversed(rows))))

    def test_model_access_requires_admin(self):
        request = RequestFactory().get("/models/")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda permission: False)
        self.assertEqual(models(request).status_code, 403)

    def test_llm_endpoint_rejects_embedded_credentials(self):
        form = LLMForm()
        for value in ["http://provider.test", "https://user:password@provider.test", "https://provider.test/?key=secret"]:
            form.cleaned_data = {"base_url": value}
            from django.core.exceptions import ValidationError

            with self.assertRaises(ValidationError):
                form.clean_base_url()

class ModelRenameTests(TestCase):
    def setUp(self):
        from identity.models import User
        from records.models import MLModel

        self.user = User.objects.create_user("rename-admin", role="admin", originals=True)
        self.model = MLModel.objects.create(name="Old model", engine="rubert",
            artifact=b"synthetic immutable artifact", metrics={}, active=True, eligible=True)
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        self.url = reverse("models-page") + "?tab=models"

    def test_metrics_use_standard_dialog_and_automatic_examples(self):
        from records.models import MLDataset

        url = self.url + "&metrics=" + self.model.pk
        response = self.client.get(url)
        self.assertContains(response, 'aria-labelledby="model-metrics-title"')
        self.assertContains(response, 'data-close-url="' + self.url + '"')
        self.assertContains(response, 'form="model-inference-backend"')
        self.assertContains(response, "Движок инференса")
        self.assertContains(response, "Утверждённые примеры подбираются автоматически")
        self.assertContains(response, "Экспорт и проверка ONNX")
        MLDataset.objects.create(name="Контрольный набор")
        response = self.client.get(url)
        self.assertNotContains(response, 'name="dataset_id"')
        self.assertContains(response, "Экспорт и проверка ONNX")

    def test_backend_rejection_keeps_metrics_dialog_open(self):
        url = self.url + "&metrics=" + self.model.pk
        response = self.client.post(url, {"action": "inference_backend",
            "model_id": self.model.pk, "backend": "onnx-fp32"})
        self.assertContains(response, 'aria-labelledby="model-metrics-title"', status_code=400)
        self.assertContains(response, "Сначала выполните экспорт ONNX", status_code=400)
        self.model.refresh_from_db()
        self.assertEqual(self.model.inference_config, {})

    def test_rename_only_changes_display_name(self):
        from records.models import Audit, MLModel

        before = MLModel.objects.filter(pk=self.model.pk).values().get()
        response = self.client.get(self.url + "&rename=" + self.model.pk)
        self.assertContains(response, "Переименовать модель")
        self.assertEqual(response.context["rename_form"]["name"].value(), "Old model")
        response = self.client.post(self.url, {"action": "rename_model",
            "model_id": self.model.pk, "name": "  Новое название  "})
        self.assertRedirects(response, self.url)
        after = MLModel.objects.filter(pk=self.model.pk).values().get()
        self.assertEqual(after, {**before, "name": "Новое название"})
        self.assertTrue(Audit.objects.filter(action="model_rename", target=self.model.pk,
            actor=self.user.pk, details={"before": "Old model", "after": "Новое название"}).exists())

    def test_publish_is_additive_and_deactivation_is_individual(self):
        from records.models import Audit, Category, CategoryRule, MLModel

        category = Category.objects.create(pk="CUSTOM_" + "b" * 32,
                                           name="Independent publication", mode="custom")
        MLModel.objects.filter(pk=self.model.pk).update(category=category)
        rule = CategoryRule.objects.create(category=category, kind="ml", title="Explicit model",
            config={"model_sha256": self.model.artifact_sha256})
        before = dict(rule.config)
        second = MLModel.objects.create(name="Second model", engine="rubert", category=category,
            artifact=b"second synthetic artifact", metrics={}, active=False, eligible=True)
        rejected = MLModel.objects.create(name="Rejected model", engine="rubert", category=category,
            artifact=b"rejected synthetic artifact", metrics={}, active=False, eligible=False)
        response = self.client.get(self.url)
        self.assertContains(response, ">Опубликовать</button>")
        self.assertNotContains(response, "Опубликовать эту версию вместо текущей?")
        self.assertNotContains(response, "Опубликовать / откатить")
        response = self.client.post(self.url, {"action": "publish", "model_id": second.pk})
        self.assertRedirects(response, self.url)
        self.assertEqual(set(MLModel.objects.filter(category=category, active=True)
                             .values_list("pk", flat=True)), {self.model.pk, second.pk})
        self.assertTrue(Audit.objects.filter(action="model_publish", target=second.pk).exists())
        from types import SimpleNamespace
        from unittest.mock import patch
        from pipeline.grouped_detection import local_prediction, ml_models

        buckets = [{"category": {"id": category.pk},
                    "rules": [{"kind": "ml", "config": {}}]}]
        models = ml_models(buckets)
        self.assertEqual({row.id for row in models.values()}, {self.model.pk, second.pk})
        with patch("pipeline.grouped_detection.enabled", return_value=True), patch(
            "app.ml_runtime.infer_models", return_value=([
                {"category": category.pk, "confidence": .91, "threshold": .95},
                {"category": category.pk, "confidence": .82, "threshold": .70},
            ], []),
        ) as infer:
            prediction = local_prediction(SimpleNamespace(kind="ml", config={}),
                                          "synthetic", category, models, {})
        self.assertEqual({row.id for row in infer.call_args.args[0]}, {self.model.pk, second.pk})
        self.assertEqual(prediction["confidence"], .82)
        response = self.client.post(self.url, {"action": "publish", "model_id": rejected.pk})
        self.assertRedirects(response, self.url)
        rejected.refresh_from_db()
        self.assertTrue(rejected.active)
        response = self.client.post(self.url, {"action": "deactivate", "model_id": self.model.pk})
        self.assertRedirects(response, self.url)
        self.assertEqual(set(MLModel.objects.filter(category=category, active=True)
                             .values_list("pk", flat=True)), {second.pk, rejected.pk})
        rule.refresh_from_db()
        self.assertEqual(rule.config, before)

    def test_invalid_name_and_permissions(self):
        for name in ("", "   ", "a" * 161):
            response = self.client.post(self.url, {"action": "rename_model",
                "model_id": self.model.pk, "name": name})
            self.assertEqual(response.status_code, 400)
        self.user.role = "analyst"
        self.user.save()
        self.assertEqual(self.client.get(self.url + "&rename=" + self.model.pk).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "rename_model",
            "model_id": self.model.pk, "name": "Forbidden"}).status_code, 403)
        self.model.refresh_from_db()
        self.assertEqual(self.model.name, "Old model")
