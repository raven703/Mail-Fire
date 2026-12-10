"""Horizon integration on Django's isolated test database. No GPU/model needed."""

import json
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from identity.models import User
from records.models import Category, CategoryRule


@override_settings(MICE_COOKIE_SECURE=False)
class HorizonIntegrationTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("horizon-admin", role="admin")
        self.category = Category.objects.create(
            pk="pack-ru2-financial-plans", name="Financial", mode="custom", match_mode="any"
        )
        self.rule = CategoryRule.objects.create(
            category=self.category,
            kind="horizon",
            risk=50,
            title="Horizon",
            config={
                "positive_hypotheses": ["Internal financial plans"],
                "excluding_hypotheses": [],
                "threshold": 0.5,
                "combine": "single",
                "aggregation": "max",
            },
        )
        self.keyword = CategoryRule.objects.create(
            category=self.category, kind="keywords", risk=50, title="Keywords", config={"phrases": ["secret"]}
        )

    def test_seed_only_existing_categories_disabled_and_no_overwrite(self):
        defaults = json.loads((Path(__file__).resolve().parents[1] / "app/horizon_defaults.json").read_text())
        for cid in set(defaults) - {self.category.pk}:
            Category.objects.create(pk=cid, name=cid, mode="custom")
        before = Category.objects.count()
        call_command("install_horizon_defaults")
        self.assertEqual(Category.objects.count(), before)
        self.assertEqual(CategoryRule.objects.filter(kind="horizon", enabled=False).count(), 12)
        call_command("install_horizon_defaults")
        self.assertEqual(CategoryRule.objects.filter(kind="horizon").count(), 13)

    def test_category_ui_exposes_hypotheses(self):
        self.client.force_login(self.actor)
        session = self.client.session
        session["mice_access_version"] = self.actor.access_version
        session.save()
        response = self.client.get(f"/categories/{self.category.pk}/?edit=1")
        self.assertContains(response, "Horizon Zero-shot")
        self.assertContains(response, "positive_hypotheses")
        response = self.client.get("/detectors/?edit=horizon")
        self.assertContains(response, "Horizon")
