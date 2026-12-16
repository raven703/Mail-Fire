from django.test import SimpleTestCase, TestCase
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


class NormalizerPreviewTests(TestCase):
    def setUp(self):
        from identity.models import User
        self.admin = User.objects.create_user("preview-admin", role="admin")
        self.other = User.objects.create_user("preview-other", role="admin")

    def test_owner_permission_and_expiry(self):
        from datetime import timedelta
        from django.utils import timezone
        from pipeline.models import WorkItem
        from records.normalizer_preview import queue, status, TTL
        job = queue(self.admin, "пробный текст", {"enabled": True})
        self.assertIsNotNone(status(self.admin, job.pk))
        self.assertIsNone(status(self.other, job.pk))
        self.admin.is_active = False
        self.assertIsNone(status(self.admin, job.pk))
        self.admin.is_active = True
        WorkItem.objects.filter(pk=job.pk).update(created_at=timezone.now()-TTL-timedelta(seconds=1))
        self.assertIsNone(status(self.admin, job.pk))

    def test_purge_cancels_and_clears_expired_text_and_output(self):
        from datetime import timedelta
        from django.utils import timezone
        from pipeline.models import WorkItem
        from records.normalizer_preview import queue, purge_expired, TTL
        job = queue(self.admin, "секретный пробный текст", {"enabled": True})
        WorkItem.objects.filter(pk=job.pk).update(created_at=timezone.now()-TTL-timedelta(seconds=1))
        purge_expired()
        job.refresh_from_db()
        self.assertEqual(job.status, WorkItem.Status.CANCELLED)
        self.assertEqual(job.payload, {})
        self.assertEqual(job.output, {})

    def test_preview_uses_draft_without_saving_settings(self):
        from django.urls import reverse
        from records.models import Setting
        self.client.force_login(self.admin)
        session = self.client.session
        session["mice_access_version"] = self.admin.access_version
        session.save()
        stored = {"enabled": False, "apply_neural": False}
        Setting.objects.update_or_create(pk="normalizer", defaults={"value": stored})
        response = self.client.post(reverse("detectors-page"), {
            "detector": "normalizer", "action": "normalizer_preview", "normalizer_v2": "1",
            "enabled": "on", "apply_neural": "on", "sensitivity": "medium",
            "preview_text": "бoмба", "rut5_scope": "selective",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["model_input"], "бомба")
        self.assertEqual(Setting.objects.get(pk="normalizer").value, stored)
