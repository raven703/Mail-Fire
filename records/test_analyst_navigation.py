from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.template import Context, Template
from django.test import SimpleTestCase

from policy_engine.templatetags.dlp_ui import category_detector_rows, config_link, detection_reason
from policy_engine.trial_presentation import trace_sections
from records.analysis_presentation import detector_summary, evaluation_analysis


class AnalystNavigationTests(SimpleTestCase):
    def test_shared_policy_headings_keep_request_for_configuration_links(self):
        user = Mock()
        user.has_perm.return_value = True
        hit = {"policy_id": "p", "name": "Saved policy", "findings": [], "risk": 50}
        with patch("records.models.Policy.objects.filter") as policies, \
             patch("records.models.Category.objects.filter") as categories, \
             patch("records.models.CategoryRule.objects.select_related") as rules:
            policies.return_value.values_list.return_value = ["p"]
            categories.return_value.values_list.return_value = []
            rules.return_value.filter.return_value = []
            context = {"request": SimpleNamespace(user=user), "hit": hit,
                       "compact_detectors": True, "perms": {"identity": {"view_originals": True}}}
            html = Template("{% include 'records/_incident_policy_evidence.html' %}").render(Context(context))
            self.assertIn('?edit=p', html)
            self.assertIn('hx-boost="false"', html)
            context.update(findings=[{"category": "c", "excerpt": "evidence"}], dlp=True,
                           show_message_policy=True, category_policies={"c": [hit]})
            html = Template("{% include 'records/_evidence.html' %}").render(Context(context))
            self.assertIn('?edit=p', html)

    def test_priority_and_partial_statuses(self):
        for state, expected in (("diagnostic", "Диагностический сигнал"),
                                ("disputed", "Спорный результат"),
                                ("review", "Требуется проверка"), ("confirmed", "Сработал")):
            analysis = {"grouped_detection": {"trace": [{"mode": "priority", "windows": [
                {"state": state, "rules": [{"id": "r", "score": .8, "threshold": .7}]},
                {"state": "negative", "rules": [{"id": "r", "score": .1, "threshold": .7}]},
            ]}]}}
            self.assertEqual(detector_summary(analysis)[0]["result"], expected)
        analysis["grouped_detection"]["trace"][0]["coverage"] = "incomplete"
        analysis["grouped_detection"]["trace"][0]["windows"] = [
            {"state": "negative", "rules": [{"id": "r", "score": .1, "threshold": .7}]}]
        self.assertEqual(detector_summary(analysis)[0]["result"], "Требуется проверка")

    def test_markers_at_all_levels_and_saved_category_names(self):
        trace = [{"role": "neural", "category": "c", "category_name": "Историческое имя",
                  "document": "Тело письма", "windows": [{"state": state} for state in
                    ("confirmed", "diagnostic", "disputed", "error")]}]
        original = deepcopy(trace)
        sections = trace_sections(trace)
        self.assertTrue(sections[0]["positive"])
        for key in ("diagnostic", "review", "error"):
            self.assertTrue(sections[0][key])
            self.assertTrue(sections[0]["steps"][0][key])
        html = Template("{% include 'policy_engine/_diagnostic_cards.html' %}").render(Context({"sections": sections}))
        self.assertIn("Историческое имя", html)
        self.assertGreaterEqual(html.count('aria-label="Есть обнаружение"'), 3)
        for label in ("Диагностический сигнал", "Ошибка проверки", "Спорный или неполный результат"):
            self.assertIn(label, html)
        self.assertEqual(trace, original)

    def test_evaluation_enrichment_without_configuration_hash(self):
        finding = {"category": "c", "rule_id": "r", "start": 1, "end": 5,
                   "excerpt": "saved", "risk": 60}
        saved = {"findings": [finding], "configuration_snapshot": {"groups": [
            {"category": {"id": "c"}, "rules": [{"id": "negative", "kind": "ml"}]}]}}
        enriched = {**finding, "risk": 30, "original_risk": 60, "risk_source": "category"}
        entry = SimpleNamespace(analysis=SimpleNamespace(results={"analysis": saved}),
                                risk_findings=[enriched], hits=[{"findings": [enriched]}])
        analysis = evaluation_analysis(entry)
        result = category_detector_rows(analysis, "c", [{"matches": [enriched]}], True)
        self.assertNotIn("evidence_only", result)
        self.assertEqual(result["total"], 2)
        wrong = {**enriched, "excerpt": "different run"}
        self.assertTrue(category_detector_rows(analysis, "c", [{"matches": [wrong]}], True)["evidence_only"])
        self.assertNotIn("_evaluation_findings", saved)

    def test_links_are_batched_safe_and_open_editor(self):
        user = Mock()
        user.has_perm.return_value = True
        rule = SimpleNamespace(pk="r", category_id="c", category=SimpleNamespace(mode="custom"), config={})
        context = Context({"request": SimpleNamespace(user=user), "objects": [
            {"id": "r"}, {"id": "c"}, {"id": "p"}]})
        with patch("records.models.Policy.objects.filter") as policies, \
             patch("records.models.Category.objects.filter") as categories, \
             patch("records.models.CategoryRule.objects.select_related") as rules:
            policies.return_value.values_list.return_value = ["p"]
            categories.return_value.values_list.return_value = ["c"]
            rules.return_value.filter.return_value = [rule]
            for _ in range(20):
                html = config_link(context, "rule", "r", '<script>old title</script>')
                self.assertIn('target="_blank"', html)
                self.assertIn('rel="noopener noreferrer"', html)
                self.assertIn('hx-boost="false"', html)
                self.assertIn('&lt;script&gt;', html)
                self.assertIn('/categories/c/rules/r/', html)
            self.assertIn('?edit=1', config_link(context, "category", "c", "Old category"))
            self.assertIn('?edit=p', config_link(context, "policy", "p", "Old policy"))
            self.assertEqual(config_link(context, "rule", "deleted", "Deleted title"), "Deleted title")
            reason = detection_reason(context, {"rule_id": "r", "historical_rule": {"title": "Old title"},
                                                "reason": 'Matched Old title <img onerror="x">'})
            self.assertEqual(reason.count('Old title'), 1)
            self.assertIn('&lt;img', reason)
            policies.assert_called_once()
            categories.assert_called_once()
            rules.assert_called_once()
        user.has_perm.return_value = False
        self.assertEqual(config_link(context, "rule", "r", "Old title"), "Old title")

    def test_link_batches_survive_template_includes(self):
        from django.template.loader import render_to_string
        user = Mock()
        user.has_perm.return_value = True
        sections = trace_sections([{"category": "c", "category_name": "Old category",
                                   "role": "neural", "windows": [{"state": "confirmed", "rules": [
                                       {"id": "r", "title": "Old rule"}]}]}] * 10)
        rule = SimpleNamespace(pk="r", category_id="c", category=SimpleNamespace(mode="custom"), config={})
        with patch("records.models.Policy.objects.filter") as policies, \
             patch("records.models.Category.objects.filter") as categories, \
             patch("records.models.CategoryRule.objects.select_related") as rules:
            policies.return_value.values_list.return_value = []
            categories.return_value.values_list.return_value = ["c"]
            rules.return_value.filter.return_value = [rule]
            html = render_to_string('policy_engine/_diagnostic_cards.html', {
                "sections": sections, "request": SimpleNamespace(user=user)})
            self.assertEqual(html.count('/categories/c/rules/r/'), 10)
            policies.assert_called_once()
            categories.assert_called_once()
            rules.assert_called_once()