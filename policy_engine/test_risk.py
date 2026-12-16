"""Category risk, compatibility, immutable policy-only decisions and native UI."""
import copy
import json
from unittest import skip
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from app.risk import apply_risks, effective_risk
from policy_engine.rules import policy_matches


class RiskResolutionTests(SimpleTestCase):
    def test_inheritance_individual_zero_and_context(self):
        category = SimpleNamespace(base_risk=95)
        for individual in (0, 85, 100):
            rule = SimpleNamespace(risk=individual, inherit_risk=True, config={})
            self.assertEqual(effective_risk(rule, category), 95)
            rule.inherit_risk = False
            self.assertEqual(effective_risk(rule, category), individual)
            rule.config = {'builtin_context': True}
            self.assertEqual(effective_risk(rule, category), 0)

    def test_real_regression_confidence_is_not_risk(self):
        finding = {'category': 'T', 'risk': 70, 'confidence': .8879, 'threshold': .7}
        conditions = {'categories': ['T'], 'min_risk': 78}
        self.assertEqual(policy_matches([finding], conditions), [])
        self.assertEqual(policy_matches([finding], {**conditions, 'risk_filter_enabled': False}), [finding])
        self.assertEqual(finding['risk'], 70)

    def test_merged_supporting_rules_and_removed_primary(self):
        finding = {'category': 'T', 'rule_id': 'a', 'source': 'custom-keywords', 'risk': 90,
                   'supporting_rules': [{'rule_id': 'a', 'risk': 90}, {'rule_id': 'b', 'risk': 20}]}
        snapshot = {'categories': {'T': {'base_risk': 95}}, 'rules': {
            'a': {'category_id': 'T', 'risk': 90, 'inherit_risk': False, 'active': False},
            'b': {'category_id': 'T', 'risk': 20, 'inherit_risk': True, 'active': True}}}
        frozen = copy.deepcopy(finding)
        result = apply_risks([finding], snapshot)
        self.assertEqual(result[0]['risk'], 95)
        self.assertEqual(result[0]['rule_id'], 'b')
        self.assertEqual(result[0]['original_risk'], 90)
        self.assertEqual(finding, frozen)
        snapshot['rules']['b']['active'] = False
        self.assertEqual(apply_risks([finding], snapshot), [])

    def test_legacy_and_builtin_context_remain_conservative(self):
        snapshot = {'categories': {'T': {'base_risk': 95, 'mode': 'builtin', 'override_builtin_risk': True}}, 'rules': {}}
        findings = [{'category': 'T', 'risk': 0}, {'category': 'T', 'risk': 50},
                    {'category': 'T', 'risk': 70, 'source': 'custom-ml', 'rule_id': 'unknown'}]
        result = apply_risks(findings, snapshot)
        self.assertEqual([r['risk'] for r in result], [0, 95, 70])
        self.assertEqual(result[-1]['risk_source'], 'stored')

    def test_all_detector_methods_use_same_risk_resolver(self):
        from app.categories import _make_finding
        category = SimpleNamespace(id='T', name='Threat', base_risk=95)
        for kind in ('keywords', 'regex', 'reference', 'ml', 'horizon', 'llm'):
            rule = SimpleNamespace(id='r', kind=kind, title='Synthetic', risk=0, inherit_risk=True, config={})
            found = _make_finding(category, rule, '', 'custom-' + kind, confidence=.8879)
            self.assertEqual(found['risk'], 95)
            self.assertEqual(found['confidence'], .8879)

    def test_disabled_detector_cannot_inflate_merged_risk(self):
        hit = {'category': 'T', 'risk': 95, 'source': 'custom-ml', 'rule_id': 'ml',
               'supporting_rules': [{'rule_id': 'ml', 'source': 'custom-ml', 'risk': 95},
                                    {'rule_id': 'text', 'source': 'custom-keywords', 'risk': 30}]}
        snapshot = {'categories': {'T': {'base_risk': 70}}, 'rules': {
            'ml': {'category_id': 'T', 'risk': 95, 'inherit_risk': False, 'active': True},
            'text': {'category_id': 'T', 'risk': 30, 'inherit_risk': False, 'active': True}},
            'detectors': {'ml': False}}
        result = apply_risks([hit], snapshot)
        self.assertEqual(result[0]['risk'], 30)
        self.assertEqual(result[0]['source'], 'custom-keywords')

    def test_policy_reasons_preserve_other_conditions(self):
        from policy_engine.risk import policy_decision
        finding = {'category': 'T', 'risk': 70, 'source': 'custom-ml'}
        policy = dict(id='p', name='P', enabled=True, archived=False, shadow=False, conditions={'min_risk': 78})
        for changes, text in [({'enabled': False}, 'отключена'), ({'archived': True}, 'архивирована'),
                              ({'shadow': True, 'conditions': {'risk_filter_enabled': False}}, 'теневом'),
                              ({'conditions': {'direction': ['OUTBOUND']}}, 'Направление'),
                              ({'conditions': {'senders': ['other']}}, 'Отправитель'),
                              ({'conditions': {'categories': ['OTHER']}}, 'категорий'),
                              ({'conditions': {'min_count': 2}}, 'Недостаточно'),
                              ({'conditions': {'categories': ['T', 'OTHER'], 'category_match': 'all'}}, 'Не все')]:
            matched, decision = policy_decision({**policy, **changes}, [finding], 'INBOUND', 'sender')
            self.assertFalse(matched)
            self.assertIn(text, decision['reason'])


class RiskDatabaseTests(TestCase):
    def setUp(self):
        from identity.models import User
        from records.models import Category, CategoryRule
        self.admin = User.objects.create_user('risk-admin', 'risk-test-password', role='admin', originals=True)
        self.category = Category.objects.create(pk='CUSTOM_' + 'a' * 32, name='Synthetic threat risk', mode='custom', base_risk=95)
        self.rule = CategoryRule.objects.create(category=self.category, kind='keywords', title='Synthetic rule',
                                               risk=70, config={'phrases': ['synthetic']})
        self.client.force_login(self.admin)
        session = self.client.session
        session['mice_access_version'] = self.admin.access_version
        session.save()

    def message(self):
        from records.models import Blob, Content, MailEvent, Message
        content = Content.objects.create(normalized_sha='a'*64, text='synthetic', analysis={'findings': [{
            'category': self.category.pk, 'rule_id': self.rule.pk, 'source': 'custom-keywords',
            'risk': 70, 'confidence': .8879, 'threshold': .7, 'start': 0, 'end': 9, 'excerpt': 'synthetic'}]})
        blob = Blob.objects.create(sha='b'*64, data=b'EML', size=3)
        message = Message.objects.create(original_sha_ref=blob, content=content, status='ANALYZED',
                                         format='eml', sender='a@example.invalid', recipients=['b@example.invalid'])
        MailEvent.objects.create(message=message, source='test', source_key='risk-synthetic')
        return message

    def test_server_and_database_range_validation(self):
        self.category.base_risk = 101
        with self.assertRaises(ValidationError):
            self.category.full_clean(exclude=['keywords', 'combination', 'description'])
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.category.save()

    def test_new_policy_defaults_and_legacy_explicit_threshold(self):
        from policy_engine.catalog_service import mutate, PolicyError
        body = {'name': 'Risk test policy', 'categories': [self.category.pk]}
        result = mutate(self.admin, body)
        self.assertFalse(result['conditions']['risk_filter_enabled'])
        result = mutate(self.admin, {**body, 'min_risk': 78}, result['id'])
        self.assertTrue(result['conditions']['risk_filter_enabled'])
        for value in ('false', 0, None):
            with self.assertRaises(PolicyError):
                mutate(self.admin, {**body, 'risk_filter_enabled': value})

    def test_frozen_risk_snapshot_history_and_idempotent_incident(self):
        from pipeline.services import claim
        from policy_engine.service import request_evaluation, evaluate
        from policy_engine.models import Evaluation
        from records.models import Incident, Policy
        policy = Policy.objects.create(name='Synthetic threat policy', conditions={'categories': [self.category.pk], 'min_risk': 78})
        message = self.message()
        original = copy.deepcopy(message.content.analysis)
        job = request_evaluation(message.pk, 'one')
        self.category.base_risk = 20
        self.category.save()
        with patch('pipeline.inference.run', side_effect=AssertionError('No inference')):
            evaluate(claim(job.pk, 'test'))
        incident = Incident.objects.get(message=message)
        self.assertEqual(incident.risk, 95)
        first = Evaluation.objects.get(job=job)
        self.assertEqual(first.risk_findings[0]['risk'], 95)
        job = request_evaluation(message.pk, 'two')
        evaluate(claim(job.pk, 'test'))
        second = Evaluation.objects.get(job=job)
        self.assertEqual(second.hits, [])
        incident.refresh_from_db()
        self.assertEqual(incident.risk, 0)
        self.assertEqual(incident.policy_hits[0]['risk'], 95)
        self.assertFalse(incident.policy_hits[0]['active'])
        self.assertEqual(incident.findings, [])
        self.assertEqual(second.settings_snapshot["incident_assessment"]["previous_risk"], 95)
        self.assertEqual(second.settings_snapshot["incident_assessment"]["risk"], 0)
        self.assertIn('20', second.decisions[0]['reason'])
        self.assertIn('78', second.decisions[0]['reason'])
        policy.conditions['risk_filter_enabled'] = False
        policy.save()
        job = request_evaluation(message.pk, 'three')
        evaluate(claim(job.pk, 'test'))
        self.assertEqual(Incident.objects.filter(message=message).count(), 1)
        incident.refresh_from_db()
        self.assertEqual(incident.risk, 20)
        message.content.refresh_from_db()
        self.assertEqual(message.content.analysis, original)
        first.refresh_from_db()
        self.assertEqual(first.risk_findings[0]['risk'], 95)
        response = self.client.get('/incidents/' + incident.pk + '/')
        self.assertContains(response, 'История оценок риска')
        self.assertContains(response, '95/100')
        self.assertContains(response, '20/100')

    def test_partial_assessment_cannot_clear_previous_risk(self):
        from pipeline.services import claim
        from policy_engine.service import request_evaluation, evaluate
        from policy_engine.models import Evaluation
        from records.models import Incident, Policy
        Policy.objects.create(name="Partial regression", conditions={"categories": [self.category.pk]})
        message = self.message()
        job = request_evaluation(message.pk, "initial")
        evaluate(claim(job.pk, "test"))
        incident = Incident.objects.get(message=message)
        original_risk = incident.risk
        self.assertGreater(original_risk, 0)
        message.content.analysis = {"findings": []}
        message.content.save(update_fields=["analysis"])
        message.status = "PARTIAL"
        message.save(update_fields=["status"])
        for request_id in ("partial-one", "partial-two"):
            job = request_evaluation(message.pk, request_id)
            evaluate(claim(job.pk, "test"))
            incident.refresh_from_db()
            self.assertEqual(incident.risk, original_risk)
            self.assertEqual(incident.findings, [])
            assessment = Evaluation.objects.get(job=job).settings_snapshot["incident_assessment"]
            self.assertTrue(assessment["retained"])
            self.assertEqual(assessment["calculated_risk"], 0)
        message.status = "ANALYZED"
        message.save(update_fields=["status"])
        job = request_evaluation(message.pk, "complete")
        evaluate(claim(job.pk, "test"))
        incident.refresh_from_db()
        self.assertEqual(incident.risk, 0)
        self.assertEqual(Incident.objects.filter(message=message).count(), 1)

    def test_legacy_threat_can_be_reevaluated_without_group_job(self):
        from app.rule_groups import OFFICE_CATEGORY
        from pipeline.services import claim
        from policy_engine.models import Evaluation
        from policy_engine.service import request_evaluation, evaluate
        message = self.message()
        message.content.analysis["configuration_snapshot"] = {
            "groups": [{"category": {"id": OFFICE_CATEGORY, "combination": {}}, "rules": []}]}
        message.content.save(update_fields=["analysis"])
        job = request_evaluation(message.pk, "legacy-threat")
        evaluate(claim(job.pk, "test"))
        self.assertTrue(Evaluation.objects.filter(job=job).exists())

    def test_targeted_scan_cannot_clear_old_hit_without_a_valid_span(self):
        from pipeline.services import claim
        from policy_engine.models import Evaluation
        from policy_engine.service import request_evaluation, evaluate
        from records.models import Incident, Policy
        Policy.objects.create(name="Targeted regression", conditions={"categories": [self.category.pk]})
        message = self.message()
        message.content.analysis["findings"][0].update(document_id="same", filename="table.xlsx", start=0, end=0)
        message.content.save(update_fields=["analysis"])
        initial = request_evaluation(message.pk, "initial-targeted")
        evaluate(claim(initial.pk, "test"))
        message.content.analysis = {"findings": [], "grouped_detection": {"trace": [{
            "coverage": "targeted", "category": self.category.pk, "document_id": "same", "document": "table.xlsx",
            "windows": [{"start": 0, "end": 18, "rules": [{"score": .1}]}]}]}}
        message.content.save(update_fields=["analysis"])
        later = request_evaluation(message.pk, "targeted")
        evaluate(claim(later.pk, "test"))
        self.assertTrue(Evaluation.objects.get(job=later).settings_snapshot["incident_assessment"]["retained"])
        self.assertEqual(Incident.objects.get(message=message).risk, 95)

    def test_warning_only_when_enabled_and_ui_has_sliders(self):
        from policy_engine.risk import configuration_warnings
        self.rule.inherit_risk = False
        self.rule.save()
        conditions = {'categories': [self.category.pk], 'min_risk': 78}
        self.assertTrue(configuration_warnings(conditions))
        self.assertFalse(configuration_warnings({**conditions, 'risk_filter_enabled': False}))
        response = self.client.get('/categories/' + self.category.pk + '/?edit=1')
        self.assertContains(response, 'Базовый риск категории')
        self.assertContains(response, 'type="range"')
        self.assertContains(response, 'data-inherit-risk')
        self.assertContains(self.client.get('/policies/?new=1'), 'name="risk_mode" value="category" checked')

    def test_native_export_roundtrip_and_old_metadata(self):
        from records.detection_settings import export_settings, parse
        native = export_settings()
        parsed = parse(json.dumps(native))
        self.assertEqual(parsed, native)
        for cat in native['categories']:
            del cat['base_risk'], cat['override_builtin_risk']
        for rule in native['rules']:
            del rule['inherit_risk']
        old = parse(json.dumps(native))
        self.assertTrue(all(not r.get('inherit_risk', False) for r in old['rules']))

    def test_export_round_trip_and_threat_stage_validation(self):
        from app.rule_groups import OFFICE_CATEGORY, threat_groups
        from records.detection_settings import export_settings, parse
        from records.models import Category, CategoryRule

        category = Category.objects.create(pk=OFFICE_CATEGORY, name="Synthetic stages", mode="custom")
        rule = CategoryRule.objects.create(category=category, kind="llm", title="Test LLM",
                                           config={"criterion": "Synthetic"})
        category.combination = {"groups": threat_groups({}, [{"id": rule.pk, "kind": rule.kind}])}
        category.save(update_fields=["combination"])
        bundle = export_settings()
        self.assertEqual(parse(json.dumps(bundle)), bundle)
        grouped = next(row for row in bundle["categories"] if row["id"] == OFFICE_CATEGORY)
        grouped["combination"]["groups"][0]["role"] = "neural"
        with self.assertRaises(ValueError):
            parse(json.dumps(bundle))

    def test_category_tabs_preserve_document_analysis_until_groups_change(self):
        import json
        from django.urls import reverse
        from records.models import CategoryRule

        self.category.match_mode = "all"
        self.category.save(update_fields=["match_mode"])
        url = reverse("category-detail", args=[self.category.pk]) + "?edit=1"
        response = self.client.get(url)
        self.assertContains(response, "category-editor-expanded")
        self.assertContains(response, "Группы правил")
        self.assertEqual(response.context["initial_groups"][0]["scope"], "document")
        self.assertContains(response, "data-risk-range")
        data = {
            "action": "save", "name": self.category.name, "group_name": self.category.group_name,
            "description": "", "active": "on", "mode": "custom", "match_mode": "all",
            "base_risk": 92, "rules-TOTAL_FORMS": 1, "rules-INITIAL_FORMS": 1,
            "rules-0-id": self.rule.pk, "rules-0-kind": "keywords", "rules-0-title": self.rule.title,
            "rules-0-priority": 100, "rules-0-enabled": "on", "rules-0-inherit_risk": "on",
            "rules-0-risk": 70, "rules-0-phrases": "synthetic",
            "groups": json.dumps(response.context["initial_groups"]),
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.category.refresh_from_db()
        from app.rule_groups import detection_combination
        snapshot = detection_combination({"match_mode": self.category.match_mode,
                                          "combination": self.category.combination})
        self.assertEqual(snapshot, {"match_mode": "all", "combination": {}})
        self.assertEqual(self.category.combination["groups"][0]["scope"], "document")
        data.update({"base_risk": 88,
                     "rules-TOTAL_FORMS": 2, "rules-1-id": "", "rules-1-kind": "keywords",
                     "rules-1-title": "Second synthetic rule", "rules-1-priority": 101,
                     "rules-1-risk": 70, "rules-1-enabled": "on", "rules-1-inherit_risk": "on",
                     "rules-1-phrases": "second",
                     "groups": json.dumps([{"title": "Together", "mode": "all", 'role': 'context', 'context_only': False,
                                            "rules": [self.rule.pk, "draft:rules-1"]},
                                           {'title': 'Detection', 'role': 'neural', 'mode': 'any', 'rules': []}])})
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.context["form"].errors if response.context else "")
        self.category.refresh_from_db()
        added = CategoryRule.objects.get(category=self.category, title="Second synthetic rule")
        self.assertEqual(self.category.base_risk, 88)
        self.assertEqual(self.category.combination["groups"][0]["rules"], [self.rule.pk, added.pk])
        self.assertEqual(self.category.combination["groups"][0]["mode"], "all")
        response = self.client.get(url + "&tab=groups")
        self.assertContains(response, "data-group-editor")
        self.assertEqual(response.context["category_initial_tab"], "groups")

        data.update({"mode": "ml", "name": "Updated grouped category", "base_risk": 42,
                     "rules-INITIAL_FORMS": 2, "rules-1-id": added.pk, "rules-0-DELETE": "on"})
        # The deleted rule is still referenced. Reject the entire edit.
        data["groups"] = json.dumps(self.category.combination["groups"])
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 400)
        self.category.refresh_from_db()
        self.assertEqual(self.category.base_risk, 88)
        self.assertTrue(CategoryRule.objects.filter(pk=self.rule.pk).exists())

        data["groups"] = json.dumps([{"title": "Remaining", 'role': 'context', 'context_only': False, "mode": "any", "rules": [added.pk]},
                                     {'title': 'Detection', 'role': 'neural', 'mode': 'any', 'rules': []}])
        data["rules-1-title"] = "Updated ML category rule"
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 302)
        self.category.refresh_from_db()
        added.refresh_from_db()
        self.assertEqual(self.category.mode, "custom")
        self.assertEqual(self.category.name, "Updated grouped category")
        self.assertEqual(self.category.base_risk, 42)
        self.assertEqual(added.title, "Updated ML category rule")
        self.assertFalse(CategoryRule.objects.filter(pk=self.rule.pk).exists())
        self.assertEqual(self.category.combination["groups"], [
            {"title": "Remaining", 'role': 'context', 'context_only': False, "mode": "any", "rules": [added.pk]},
            {'title': 'Detection', 'role': 'neural', 'mode': 'any', 'rules': []},
        ])

        data.pop("groups")
        data["base_risk"] = 0
        data.pop("rules-0-DELETE")
        data.update({"rules-TOTAL_FORMS": 1, "rules-INITIAL_FORMS": 1, "rules-0-id": added.pk})
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        self.category.refresh_from_db()
        self.assertEqual(self.category.base_risk, 42)

    def test_category_editor_save_keeps_rules_tab_and_refreshes_rule_ids(self):
        from django.urls import reverse
        from records.models import CategoryRule

        url = reverse("category-detail", args=[self.category.pk]) + "?edit=1&kind=custom&q=Synthetic"
        response = self.client.get(url)
        self.assertContains(response, "data-category-save-editor")
        self.assertContains(response, 'name="keep_editor" value="1"')
        self.assertContains(response, ">Закрыть</button>")
        saved_rules = [self.rule]
        for index in range(2):
            groups = copy.deepcopy(response.context["initial_groups"])
            groups[0]["rules"].append(f"draft:rules-{len(saved_rules)}")
            data = {
                "action": "save", "keep_editor": "1", "editor_tab": "rules",
                "name": self.category.name, "group_name": self.category.group_name,
                "description": "", "active": "on", "base_risk": 92,
                "rules-TOTAL_FORMS": len(saved_rules) + 1,
                "rules-INITIAL_FORMS": len(saved_rules),
                "groups": json.dumps(groups),
            }
            for position, rule in enumerate(saved_rules + [None]):
                prefix = f"rules-{position}-"
                values = {"id": rule.pk if rule else "", "kind": "keywords",
                          "title": rule.title if rule else f"Added rule {index}",
                          "priority": 100 + position, "enabled": "on",
                          "inherit_risk": "on", "risk": 70, "phrases": "synthetic"}
                data.update({prefix + key: value for key, value in values.items()})
            response = self.client.post(url, data, follow=True, HTTP_HX_REQUEST="true")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["category_initial_tab"], "rules")
            self.assertTrue(response.context["category_editor_saved"])
            self.assertContains(response, "Изменения сохранены")
            self.assertEqual(response.context["rules_form"].initial_form_count(), len(saved_rules) + 1)
            url = response.redirect_chain[-1][0]
            self.assertIn("kind=custom", url)
            self.assertIn("q=Synthetic", url)
            self.assertEqual(response.headers["HX-Replace-Url"], url)
            saved_rules = list(CategoryRule.objects.filter(category=self.category).order_by("priority", "pk"))
            self.assertEqual(len(saved_rules), index + 2)
            self.assertNotIn("draft:", json.dumps(response.context["initial_groups"]))

        data["base_risk"] = 101
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "data-unsaved-response", status_code=400)
        self.assertFalse(response.context["category_editor_saved"])
        self.assertEqual(response.context["category_initial_tab"], "rules")
        self.assertEqual(response.context["form"]["base_risk"].value(), "101")
        self.assertEqual(response.context["rules_form"].forms[-1]["title"].value(), "Added rule 1")
        self.assertEqual(CategoryRule.objects.filter(category=self.category).count(), 3)

    def test_bulk_inheritance_preserves_disabled_and_deleted_rules(self):
        from policy_engine.category_pages import CategoryForm, save_category
        from records.models import CategoryRule
        from django.utils import timezone
        self.rule.inherit_risk = False
        self.rule.enabled = False
        self.rule.save()
        removed = CategoryRule.all_objects.create(category=self.category, kind='keywords', risk=0,
                                                  inherit_risk=False, deleted_at=timezone.now(), config={})
        form = CategoryForm({'name': self.category.name, 'group_name': 'Test', 'mode': 'custom',
                             'match_mode': 'any', 'base_risk': 95, 'inherit_all': 'on'}, instance=self.category)
        self.assertTrue(form.is_valid(), form.errors)
        save_category(self.admin, form, None)
        self.rule.refresh_from_db()
        removed.refresh_from_db()
        self.assertTrue(self.rule.inherit_risk)
        self.assertFalse(self.rule.enabled)
        self.assertFalse(removed.inherit_risk)

    def test_setup_profile_keeps_categories_and_policy_conditions(self):
        from django.core.management import call_command
        from io import StringIO
        from records.models import Category, Policy
        original_ids = set(Category.objects.values_list('pk', flat=True))
        policy = Policy.objects.create(name='Existing setup policy', conditions={
            'categories': [self.category.pk], 'direction': ['INBOUND'], 'min_count': 2,
            'category_match': 'all', 'min_risk': 78, 'senders': ['a@example.invalid']})
        before = copy.deepcopy(policy.conditions)
        call_command('configure_category_risk', stdout=StringIO())
        policy.refresh_from_db()
        self.assertEqual(policy.conditions, before)
        call_command('configure_category_risk', apply=True, stdout=StringIO())
        policy.refresh_from_db()
        self.assertEqual(policy.conditions, {**before, 'risk_filter_enabled': False})
        self.assertEqual(set(Category.objects.values_list('pk', flat=True)), original_ids)

    def test_builtin_risk_editor_does_not_change_detector_definition(self):
        from records.models import Category
        category, _ = Category.objects.update_or_create(pk='MALWARE', defaults={'name': 'Synthetic native malware', 'mode': 'builtin'})
        category.unified_rules = False  # Compatibility route for unmigrated legacy callers.
        category.save(update_fields=['unified_rules'])
        response = self.client.post('/categories/MALWARE/?edit=1', {
            'base_risk': '95', 'override_builtin_risk': 'on', 'name': 'Should not change', 'mode': 'custom'})
        self.assertEqual(response.status_code, 302)
        category.refresh_from_db()
        self.assertEqual(category.name, 'Synthetic native malware')
        self.assertEqual(category.mode, 'builtin')
        self.assertEqual(category.base_risk, 95)
        self.assertTrue(category.override_builtin_risk)


class RiskMigrationTests(TransactionTestCase):
    @skip('Requires downgrade through forward-only 0015; forward 0020 upgrade covered in records.test_unified_detectors')
    def test_existing_rules_and_policy_semantics_are_preserved(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        before = [('records', '0010_readreceipt')]
        after = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(before)
            old = executor.loader.project_state(before).apps
            category = old.get_model('records', 'Category').objects.create(pk='migration-risk', name='Migration synthetic', mode='custom')
            Rule = old.get_model('records', 'CategoryRule')
            for risk in (0, 70, 100):
                Rule.objects.create(category=category, kind='keywords', risk=risk, config={})
            policy = old.get_model('records', 'Policy').objects.create(name='Migration threshold', conditions={'min_risk': 78})
            executor = MigrationExecutor(connection)
            executor.migrate(after)
            new = executor.loader.project_state(after).apps
            self.assertEqual(list(new.get_model('records', 'CategoryRule').objects.filter(category_id=category.pk).order_by('risk').values_list('risk', 'inherit_risk')), [(0, False), (70, False), (100, False)])
            self.assertEqual(new.get_model('records', 'Category').objects.get(pk=category.pk).base_risk, 100)
            self.assertEqual(new.get_model('records', 'Policy').objects.get(pk=policy.pk).conditions, {'min_risk': 78})
        finally:
            MigrationExecutor(connection).migrate(after)