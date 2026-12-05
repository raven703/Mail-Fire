"""Regression coverage for pending soft deletes in category editor."""
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import TestCase

from policy_engine.category_pages import category_rules
from records.models import Category, CategoryRule


class CategoryDeletionTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(pk="category-delete-test", name="Delete test", mode="custom")
        self.rule = CategoryRule.objects.create(category=self.category, title="Saved rule",
                                               kind="keywords", config={"phrases": ["example"]})

    def deleted_formset(self):
        return category_rules({
            "rules-TOTAL_FORMS": "1", "rules-INITIAL_FORMS": "1",
            "rules-MIN_NUM_FORMS": "0", "rules-MAX_NUM_FORMS": "100",
            "rules-0-id": self.rule.pk, "rules-0-DELETE": "on",
        }, self.category)

    def test_deleted_rule_hidden_on_validation_failure_without_db_mutation(self):
        formset = self.deleted_formset()
        self.assertFalse(formset.is_valid())
        self.assertIn("Активной категории нужно", str(formset.non_form_errors()))
        html = render_to_string("policy_engine/_category_rules.html", {"rules_form": formset})
        self.assertIn('hidden data-deleted', html)
        self.assertNotIn('Отменить удаление', html)
        self.assertTrue(CategoryRule.objects.filter(pk=self.rule.pk).exists())

    def test_disabled_category_can_save_without_active_rules(self):
        formset = self.deleted_formset()
        formset.require_enabled = False
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save(commit=False)
        self.assertEqual([rule.pk for rule in formset.deleted_objects], [self.rule.pk])
        self.assertTrue(CategoryRule.objects.filter(pk=self.rule.pk).exists())
