"""Full-size POST regressions for the category editor."""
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
        return data

    def test_large_post_persists_modes_thresholds_and_enabled(self):
        data = self.payload()
        self.assertGreater(len(data), 1000)
        data.pop('rules-11-enabled')
        data.update(match_mode='priority', leader=data['rules-0-id'], supporter=data['rules-1-id'],
                    upper='.91', lower='.42', support_threshold='.63')
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 302)
        self.category.refresh_from_db()
        self.assertEqual(self.category.match_mode, 'priority')
        self.assertEqual(self.category.combination['upper'], .91)
        self.assertEqual(self.category.combination['lower'], .42)
        self.assertEqual(self.category.combination['support_threshold'], .63)
        self.assertFalse(CategoryRule.objects.get(pk=data['rules-11-id']).enabled)
        for mode in ('all', 'any'):
            data['match_mode'] = mode
            data['rules-11-enabled'] = 'on'
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
            self.category.refresh_from_db()
            self.assertEqual(self.category.match_mode, mode)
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

    def test_priority_requires_each_field(self):
        data = self.payload()
        data.update(match_mode='priority', leader='', supporter='', upper='', lower='', support_threshold='')
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 400)
        for field in ('leader', 'supporter', 'upper', 'lower', 'support_threshold'):
            self.assertIn(field, response.context['form'].errors)
        self.category.refresh_from_db()
        self.assertNotEqual(self.category.match_mode, 'priority')
