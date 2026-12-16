from django.test import SimpleTestCase
from django.template.loader import get_template
from records.detectors import NormalizerForm


class NormalizerFormTests(SimpleTestCase):
    def test_explicit_controls_and_legacy_post(self):
        old = NormalizerForm({"enabled": "on", "mode": "augment", "sensitivity": "high"})
        self.assertTrue(old.is_valid(), old.errors)
        self.assertEqual(old.cleaned_data["mode"], "augment")
        self.assertTrue(old.cleaned_data["apply_keywords"])
        self.assertFalse(old.cleaned_data["apply_neural"])
        new = NormalizerForm({"normalizer_v2": "1", "enabled": "on", "mode": "detect",
            "sensitivity": "medium", "apply_neural": "on", "rut5_enabled": "on",
            "rut5_scope": "selective"})
        self.assertTrue(new.is_valid(), new.errors)
        self.assertTrue(new.cleaned_data["apply_neural"])
        self.assertTrue(new.cleaned_data["rut5_enabled"])
        self.assertFalse(new.cleaned_data["apply_keywords"])
        self.assertEqual(new.cleaned_data["mode"], "detect")

    def test_templates_compile(self):
        for template in ("records/detectors.html", "records/_normalizer_preview.html",
                         "policy_engine/_rule_editor.html", "policy_engine/_group_trace.html"):
            get_template(template)
