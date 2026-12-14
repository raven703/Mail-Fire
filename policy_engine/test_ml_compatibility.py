from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.template.loader import render_to_string

from policy_engine.ml_compatibility import incompatibility
from policy_engine.rule_forms import StructuredRuleForm
from records.models import CategoryRule


class MLCompatibilityTests(SimpleTestCase):
    def model(self, char, engine, category, labels=None, active=True, **metrics):
        return SimpleNamespace(name=char, artifact_sha256=char * 64, engine=engine,
            category_id=category, active=active, eligible=False,
            metrics={"threshold": .7, "labels": labels, "thresholds": [.2, .4], **metrics})

    def setUp(self):
        self.binary = self.model("a", "rubert-multitask", "threat", active=False)
        self.foreign = self.model("b", "rubert", "finance")
        self.tfidf = self.model("c", "tfidf", None, ["finance", "pricing"])
        self.shared = self.model("d", "tfidf", None, ["finance", "threat"])
        self.smoke = self.model("e", "rubert", "threat", smoke_only=True)
        self.models = [self.binary, self.foreign, self.tfidf, self.shared, self.smoke]

    def form(self, data=None, instance=None, category_id="threat"):
        with patch("policy_engine.rule_forms.Reference.objects") as refs, \
             patch("policy_engine.rule_forms.MLModel.objects") as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = self.models
            return StructuredRuleForm(data, instance=instance, category_id=category_id)

    def data(self, sha, enabled=True):
        return {"title": "ML", "kind": "ml", "priority": 10, "risk": 70,
                "model_sha256": sha, "model_thresholds": "on", "enabled": "on" if enabled else ""}

    def test_only_compatible_models_in_choices_and_auto_summary(self):
        form = self.form()
        self.assertEqual(set(dict(form.fields["model_sha256"].choices)), {"", "a"*64, "d"*64})
        self.assertNotIn("b", form.fields["model_sha256"].widget.attrs["data-active-thresholds"].split(":")[0])
        self.assertEqual(form.model_threshold(self.shared), .4)

    def test_tfidf_requires_category_and_valid_metadata(self):
        self.assertTrue(incompatibility(self.tfidf, "threat"))
        self.assertFalse(incompatibility(self.tfidf, "finance"))
        self.assertTrue(incompatibility(self.model("f", "tfidf", None, None), "threat"))
        self.assertTrue(incompatibility(self.model("f", "rubert", None), "threat"))

    @patch.object(CategoryRule, "validate_unique")
    def test_forged_incompatible_post_rejected_even_disabled(self, _):
        for char in "bce":
            for enabled in (True, False):
                form = self.form(self.data(char*64, enabled))
                self.assertFalse(form.is_valid(), form.errors)
                self.assertIn("model_sha256", form.errors)
        self.assertTrue(self.form(self.data("d"*64)).is_valid())
        self.assertTrue(self.form(self.data("a"*64)).is_valid())

    @patch.object(CategoryRule, "validate_unique")
    def test_legacy_invalid_can_be_disabled_but_not_enabled(self, _):
        original = {"model_sha256": "c"*64, "min_confidence": .83}
        instance = CategoryRule(category_id="threat", kind="ml", config=original.copy(), enabled=True)
        form = self.form(instance=instance)
        self.assertIn("c"*64, dict(form.fields["model_sha256"].choices))
        self.assertIn("Сохранённая привязка несовместима", render_to_string("policy_engine/_rule_editor.html", {"rule": form}))
        self.assertFalse(self.form(self.data("c"*64), instance).is_valid())
        disabled = self.form(self.data("c"*64, False), instance)
        self.assertTrue(disabled.is_valid(), disabled.errors)
        self.assertEqual(disabled.instance.config, original)
        self.assertFalse(disabled.instance.enabled)
        self.assertFalse(self.form(self.data("c"*64), disabled.instance).is_valid())
        corrected = self.form(self.data("d"*64), disabled.instance)
        self.assertTrue(corrected.is_valid(), corrected.errors)
        self.assertEqual(corrected.instance.config["model_sha256"], "d"*64)

    @patch.object(CategoryRule, "validate_unique")
    def test_missing_legacy_binding_can_be_disabled_without_replacing_sha(self, _):
        original = {"model_sha256": "f"*64, "min_confidence": .7, "dual_threshold": True}
        instance = CategoryRule(category_id="threat", kind="ml", config=original.copy())
        form = self.form(self.data("f"*64, False), instance)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config, original)

    @patch.object(CategoryRule, "validate_unique")
    def test_no_category_yet_allows_auto_not_explicit(self, _):
        form = self.form(category_id=None)
        self.assertEqual(set(dict(form.fields["model_sha256"].choices)), {""})
        self.assertFalse(self.form(self.data("a"*64), category_id=None).is_valid())
        self.assertTrue(self.form(self.data(""), category_id=None).is_valid())

    def test_category_formset_passes_trusted_id_to_empty_rule(self):
        from policy_engine.category_pages import category_rules
        from records.models import Category
        with patch("policy_engine.rule_forms.Reference.objects") as refs, \
             patch("policy_engine.rule_forms.MLModel.objects") as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = self.models
            form = category_rules(None, Category(pk="threat")).empty_form
        self.assertEqual(form.category_id, "threat")
        self.assertEqual(set(dict(form.fields["model_sha256"].choices)), {"", "a"*64, "d"*64})
