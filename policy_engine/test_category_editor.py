"""Full-size POST regressions for the category editor."""
import json
from django.test import TestCase
from django.template.loader import render_to_string

from identity.models import User
from policy_engine.category_pages import category_rules
from records.models import Category, CategoryRule


class CategoryEditorTests(TestCase):
    def setUp(self):
        actor = User.objects.create_superuser('editor-admin', 'editor-test-password')
        self.client.force_login(actor)
        session = self.client.session
        session['mice_access_version'] = actor.access_version
        session.save()
        self.category = Category.objects.create(pk='RU4-editor-test', name='Редактор RU4', mode='custom')
        for i in range(12):
            CategoryRule.objects.create(category=self.category, title=f'Правило {i}', kind='keywords',
                                        config={'phrases': ['secret']})
        self.url = f'/categories/{self.category.pk}/?edit=1'

    def payload(self):
        rules = category_rules(None, self.category)
        data = {'name': self.category.name, 'group_name': 'RU4', 'mode': 'custom',
                'match_mode': 'any', 'active': 'on', 'rules-TOTAL_FORMS': '12', 'rules-INITIAL_FORMS': '12'}
        for form in rules:
            for name in form.fields:
                value = form[name].value()
                if isinstance(value, bool):
                    if value:
                        data[form.add_prefix(name)] = 'on'
                elif value is not None and not isinstance(value, (list, tuple)):
                    data[form.add_prefix(name)] = value
        data["groups"] = json.dumps([
            {"title": "Подготовка контекста", "role": "context", "mode": "any", "context_only": False,
             "rules": [data[f"rules-{i}-id"] for i in range(12)]},
            {"title": "Нейросетевое обнаружение", "role": "neural", "mode": "any", "rules": []},
        ])
        return data

    def test_large_post_persists_modes_thresholds_and_enabled(self):
        data = self.payload()
        self.assertGreater(len(data), 1000)
        data.pop('rules-11-enabled')
        leader, supporter = data["rules-0-id"], data["rules-1-id"]
        group = {"title": "Приоритет", "mode": "priority", "rules": [leader, supporter],
                 "leader": leader, "supporter": supporter, "upper": .91, "lower": .42,
                 "support_threshold": .63, "strong_action": "incident", "llm": False, "llm_threshold": .75}
        group["role"] = "neural"
        data["groups"] = json.dumps([{"title": "Остальные", "role": "context", "mode": "any",
            "context_only": False, "rules": [data[f"rules-{i}-id"] for i in range(2, 12)]}, group])
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 302)
        self.category.refresh_from_db()
        self.assertEqual(self.category.combination["groups"][1]["upper"], .91)
        self.assertEqual(self.category.combination["groups"][1]["lower"], .42)
        self.assertFalse(CategoryRule.objects.get(pk=data['rules-11-id']).enabled)
        for mode in ('all', 'any'):
            groups = json.loads(self.payload()["groups"])
            groups[0]["mode"] = mode
            data["groups"] = json.dumps(groups)
            data['rules-11-enabled'] = 'on'
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
            self.category.refresh_from_db()
            self.assertEqual(self.category.combination["groups"][0]["mode"], mode)
            self.assertTrue(CategoryRule.objects.get(pk=data['rules-11-id']).enabled)

    def test_inactive_low_threshold_rule_does_not_block_saving_another_rule(self):
        rules = list(CategoryRule.objects.filter(category=self.category).order_by('priority', 'pk'))
        rules[0].kind = 'ml'
        rules[0].enabled = False
        rules[0].config = {'min_confidence': .002263581147417426}
        rules[0].save()
        rules[1].enabled = False
        rules[1].save()
        data = self.payload()
        data['rules-1-enabled'] = 'on'
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 302)
        rules[0].refresh_from_db()
        rules[1].refresh_from_db()
        self.assertFalse(rules[0].enabled)
        self.assertEqual(rules[0].config['min_confidence'], .002263581147417426)
        self.assertTrue(rules[1].enabled)

    def test_invalid_category_and_formset_are_both_visible(self):
        data = self.payload()
        data.update(name='', **{'rules-0-title': ''})
        response = self.client.post(self.url, data, HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response['X-MICE-Form-Errors'], 'true')
        self.assertTrue(response.context['form'].errors)
        self.assertTrue(response.context['rules_form'].errors[0])
        self.assertContains(response, 'Изменения не сохранены', status_code=400)
        self.assertContains(response, 'data-category-validation-summary', status_code=400)
        self.assertContains(response, 'data-unsaved-response', status_code=400)
        self.assertEqual(response.context['category_initial_tab'], 'rules')

    def test_successful_save_keeps_clean_editor_open(self):
        data = self.payload()
        data.update(keep_editor='1', editor_tab='rules')
        response = self.client.post(self.url, data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-category-save-editor')
        self.assertContains(response, 'Изменения сохранены')
        self.assertNotContains(response, 'data-unsaved-response')
        self.assertContains(response, 'novalidate')
        self.assertEqual(response.context['category_initial_tab'], 'rules')

    def test_independent_detection_switch_uses_existing_formset(self):
        from policy_engine.group_pages import group_rows

        data = self.payload()
        rule_id = data['rules-0-id']
        data['rules-0-independent_detection'] = 'on'
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        rule = CategoryRule.objects.get(pk=rule_id)
        self.assertIs(rule.config['independent_detection'], True)
        row = next(row for row in group_rows(self.category) if row['id'] == rule_id)
        self.assertTrue(row['independent_detection'])

        data = self.payload()
        data.pop('rules-0-independent_detection')
        invalid = {**data, 'name': ''}
        self.assertEqual(self.client.post(self.url, invalid).status_code, 400)
        rule.refresh_from_db()
        self.assertIs(rule.config['independent_detection'], True)
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        rule.refresh_from_db()
        self.assertNotIn('independent_detection', rule.config)
        row = next(row for row in group_rows(self.category) if row['id'] == rule_id)
        self.assertFalse(row['independent_detection'])

    def test_category_save_rolls_back_when_model_binding_disappears(self):
        from unittest.mock import patch
        from policy_engine.category_pages import save_category_rule

        data = self.payload()
        original_name = self.category.name
        rule_ids = [data["rules-0-id"], data["rules-1-id"]]
        original_titles = dict(CategoryRule.objects.filter(pk__in=rule_ids).values_list("pk", "title"))
        data.update(name="Изменённая категория", **{
            "rules-0-title": "Changed first rule",
            "rules-1-title": "Changed second rule",
        })
        calls = []

        def fail_second(rule):
            calls.append(rule.pk)
            if len(calls) == 2:
                raise ValueError("Назначенная модель больше недоступна.")
            return save_category_rule(rule)

        with patch("policy_engine.category_pages.save_category_rule", side_effect=fail_second):
            response = self.client.post(self.url, data)
        self.assertEqual(len(calls), 2)
        self.assertEqual(response.status_code, 400)
        self.category.refresh_from_db()
        self.assertEqual(self.category.name, original_name)
        self.assertEqual(dict(CategoryRule.objects.filter(pk__in=rule_ids).values_list("pk", "title")),
                         original_titles)

    def test_missing_management_form_never_saves(self):
        data = self.payload()
        del data['rules-TOTAL_FORMS']
        data['description'] = 'must not persist'
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context['rules_form'].non_form_errors())
        self.category.refresh_from_db()
        self.assertNotEqual(self.category.description, 'must not persist')

    def test_static_urls_are_content_versioned(self):
        html = render_to_string('identity/base.html')
        self.assertRegex(html, r'workspace-controls\.js\?v=[0-9a-f]{16}')
        self.assertRegex(html, r'controls\.css\?v=[0-9a-f]{16}')

    def test_reject_third_group_and_preserve_existing_settings(self):
        data = self.payload()
        groups = json.loads(data["groups"])
        groups.append({"title": "Extra", "role": "context", "mode": "any", "rules": []})
        data["groups"] = json.dumps(groups)
        before = self.category.combination
        self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.category.refresh_from_db()
        self.assertEqual(self.category.combination, before)

    def test_priority_requires_each_field(self):
        data = self.payload()
        data["groups"] = json.dumps([{"title": "Приоритет", "mode": "priority",
                                     "rules": [data["rules-0-id"], data["rules-1-id"]]}])
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["group_error"])
        self.category.refresh_from_db()
        self.assertNotEqual(self.category.match_mode, 'priority')

    def test_existing_modes_keep_identical_detection_and_risk_snapshots_after_save(self):
        from unittest.mock import patch
        from pipeline.grouped_detection import analyze
        from pipeline.evidence import configuration, without_grouped
        from policy_engine.risk import risk_snapshot

        rows = list(CategoryRule.objects.filter(category=self.category).order_by("priority", "pk"))
        rows[1].kind = "ml"
        rows[1].config = {"min_confidence": .42}
        rows[1].save()
        rows[2].kind = "llm"
        rows[2].config = {"criterion": "Classify the synthetic message", "min_confidence": .77}
        rows[2].save()
        rows[-1].enabled = False
        rows[-1].save()
        before_rules = list(CategoryRule.objects.filter(category=self.category).order_by("pk").values())

        for mode in ("any", "all", "priority"):
            with self.subTest(mode=mode):
                settings = ({"leader": rows[1].pk, "supporter": rows[0].pk, "upper": .91, "lower": 0,
                             "support_threshold": .63} if mode == "priority" else {})
                Category.objects.filter(pk=self.category.pk).update(match_mode=mode, combination=settings)
                self.category.refresh_from_db()
                before = configuration()
                before_risk = risk_snapshot()
                data = self.payload()
                response = self.client.get(self.url)
                data["groups"] = json.dumps(response.context["initial_groups"])
                self.assertEqual(self.client.post(self.url, data).status_code, 302)
                self.category.refresh_from_db()
                self.assertEqual([g["role"] for g in self.category.combination["groups"]], ["context", "neural"])
                group = self.category.combination["groups"][1]
                self.assertEqual(group["scope"], "document")
                self.assertEqual(len(group["rules"]), len(rows))
                # Stage titles/order are editor metadata, not detector decisions.
                def decisions(snapshot):
                    from app.rule_groups import detection_combination
                    return {b['category']['id']: detection_combination(b['category'])['match_mode']
                            for b in snapshot['groups']}
                self.assertEqual(decisions(configuration()), decisions(before))
                self.assertEqual(risk_snapshot()['rules'], before_risk['rules'])
                self.assertEqual(list(CategoryRule.objects.filter(category=self.category).order_by("pk").values()),
                                 before_rules)
                self.assertFalse(any(b["category"]["id"] == self.category.pk
                                     for b in without_grouped(configuration())["groups"]))
                bucket = next(b for b in configuration()["groups"] if b["category"]["id"] == self.category.pk)
                self.assertEqual(bucket["category"]["combination"]["groups"][0]["role"], "neural")
                if mode == "priority":
                    for text, score, expected in (("public", .95, True), ("public", .6, False),
                                                  ("secret", .6, True), ("secret", None, False)):
                        with patch("pipeline.grouped_detection.ml_models", return_value={}), \
                             patch("pipeline.grouped_detection.local_prediction",
                                   return_value={"confidence": score} if score is not None else None):
                            result = analyze([("body", "", text)], {"groups": [bucket], "settings": {}})
                        self.assertEqual(bool(result["findings"]), expected)
