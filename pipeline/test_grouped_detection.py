from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from app.rule_groups import OFFICE_CATEGORY, validate_groups, validate_threat_groups, threat_groups
from pipeline.grouped_detection import analyze, priority_result, filter_ocr_text, review_needed


class GroupedDetectionTests(SimpleTestCase):
    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.enabled", return_value=True)
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .2, "threshold": .7})
    def test_rule_direction_and_attachment_limit_skip_only_target(self, predict, enabled, models):
        group = {"title": "Models", "role": "neural", "mode": "any", "rules": ["h", "m"], "scope": "document"}
        config = self.config(group)
        bucket = config["groups"][0]
        bucket["category"].update(id="scope-test", mail_directions=["INBOUND"])
        bucket["rules"] = [r for r in bucket["rules"] if r["id"] in group["rules"]]
        next(r for r in bucket["rules"] if r["id"] == "m")["config"] = {"max_attachment_chars": 10}
        parts = [("body", "", "sample content"), ("attachment", "report.pdf", "long attachment content")]
        config["mail_direction"] = "INBOUND"
        result = analyze(parts, config)
        self.assertEqual([call.args[0].id for call in predict.call_args_list].count("m"), 1)
        self.assertEqual([call.args[0].id for call in predict.call_args_list].count("h"), 2)
        self.assertEqual(
            {(row["rule_id"], row["document_id"]) for row in result["rule_checks"]
             if row["reason_code"] == "attachment_rule_limit"},
            {("m", "attachment")},
        )
        self.assertTrue(all(step["coverage"] != "incomplete" for step in result["trace"]))
        predict.reset_mock()
        config["mail_direction"] = "INTERNAL"
        result = analyze(parts, config)
        predict.assert_not_called()
        self.assertTrue(result["rule_checks"])
        self.assertFalse(result["trace"])
        bucket["rules"][0]["config"]["mail_directions"] = ["INTERNAL"]
        allowed = bucket["rules"][0]["id"]
        result = analyze(parts, config)
        self.assertTrue(predict.call_args_list)
        self.assertEqual({call.args[0].id for call in predict.call_args_list}, {allowed})
        self.assertFalse(review_needed(result))

    def test_dual_exact_candidates_project_original_offsets(self):
        from types import SimpleNamespace
        from app.semantic_text import prepare
        model = SimpleNamespace(id='dual-model', name='2HEAD', engine='rubert-multitask',
                                category_id='dual-test', metrics={'threshold': .001},
                                artifact=b'example', active=True)
        import hashlib
        sha = hashlib.sha256(model.artifact).hexdigest()
        group = {'title': 'Mixed', 'role': 'neural', 'mode': 'all',
                 'rules': ['e', 'm'], 'scope': 'document'}
        text = 'https://example.org/tracking\nHeader\n\nA complete marker assertion.\n\nFooter'
        for kind, exact in (('keywords', {'phrases': ['marker'], 'match_type': 'word'}),
                            ('regex', {'pattern': 'marker'})):
            config = self.config(group)
            bucket = config['groups'][0]
            bucket['category']['id'] = 'dual-test'
            bucket['rules'] = [r for r in bucket['rules'] if r['id'] in ('e', 'm')]
            bucket['rules'][0]['config'] = {'model_sha256': sha, 'min_confidence': .7, 'dual_threshold': True}
            bucket['rules'][1].update(kind=kind, config=exact)
            def infer(artifact, prepared, category, lower, upper, *, exact_spans):
                self.assertEqual(prepared, prepare(text))
                self.assertEqual(len(exact_spans), 1)
                span = exact_spans[0]
                self.assertEqual(prepared[span['start']:span['end']], 'marker')
                return {'category': category, 'confidence': .8, 'threshold': upper,
                        'dual_threshold': {'primary_score': .02, 'model_threshold': lower,
                                           'rule_threshold': upper, 'checks': [], 'bio_spans': [],
                                           'decision': 'context_confirmed'}}
            with patch('pipeline.grouped_detection.ml_models', return_value={sha: model}), \
                 patch('pipeline.grouped_detection.enabled', return_value=True), \
                 patch('pipeline.grouped_detection.regex_spans',
                       return_value=[(text.index('marker'), text.index('marker') + 6)]), \
                 patch('app.ml_engines.infer_binary_dual', side_effect=infer) as predict:
                result = analyze([('body', '', text)], config)
            self.assertTrue(result['findings'], kind)
            predict.assert_called_once()
            hit = next(h for h in result['findings'] if h['rule_id'] == 'm')
            self.assertEqual(hit['dual_threshold']['primary_score'], .02)
            self.assertEqual(hit['model_input_text'], prepare(text))
            with patch('pipeline.grouped_detection.ml_models', return_value={sha: model}), \
                 patch('pipeline.grouped_detection.enabled', return_value=True), \
                 patch('pipeline.grouped_detection.regex_spans',
                       return_value=[(text.index('marker'), text.index('marker') + 6)]), \
                 patch('app.ml_engines.infer_binary_dual', side_effect=RuntimeError('inference failed')):
                result = analyze([('body', '', text)], config)
            self.assertFalse(result['findings'])
            self.assertTrue(any(rule.get('error') == 'RuntimeError' for step in result['trace']
                                for window in step['windows'] for rule in window.get('rules', [])))

    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction')
    def test_dual_context_groups_and_incomplete_diagnostics(self, predict, _):
        from django.template.loader import render_to_string
        from policy_engine.trial_presentation import trace_sections
        trace = {'primary_score': .02, 'model_threshold': .001,
                 'rule_threshold': .7, 'decision': 'context_confirmed',
                 'bio_spans': [], 'checks': [{'start': 0, 'end': 6, 'score': .8, 'source': 'local_context'}]}
        for mode in ('any', 'all', 'priority'):
            group = {'title': 'Dual', 'role': 'neural', 'mode': mode, 'rules': ['h', 'm'],
                     'scope': 'document', 'leader': 'm', 'supporter': 'h', 'lower': .1,
                     'upper': .2, 'support_threshold': .5, 'strong_action': 'incident', 'llm': False}
            config = self.config(group)
            config['groups'][0]['category']['id'] = 'dual-test'
            config['groups'][0]['rules'][1]['config'] = {'dual_threshold': True, 'min_confidence': .7}
            predict.side_effect = lambda rule, *args: ({'confidence': .8, 'threshold': .7,
                'dual_threshold': trace} if rule.kind == 'ml' else {'confidence': .9, 'threshold': .7})
            result = analyze([('body', '', 'A complete contextual assertion')], config)
            self.assertTrue(result['findings'], mode)
            html = render_to_string('policy_engine/_diagnostic_cards.html',
                                    {'sections': trace_sections(result['trace'])})
            self.assertIn('Подтверждено локальным контекстом', html)
            self.assertIn('Первичная оценка', html)
            predict.side_effect = lambda rule, *args: ({'coverage': 'incomplete',
                'dual_threshold': {**trace, 'decision': 'incomplete'}} if rule.kind == 'ml'
                else {'confidence': .1, 'threshold': .7})
            result = analyze([('body', '', 'A complete contextual assertion')], config)
            self.assertFalse(result['findings'], mode)
            self.assertTrue(any(step['coverage'] == 'incomplete' for step in result['trace']))
            dual_windows = [window for step in result['trace'] for window in step['windows']
                            if any(rule.get('dual_threshold') for rule in window.get('rules', []))]
            self.assertTrue(dual_windows)
            self.assertTrue(all(window['state'] != 'negative' for window in dual_windows))
            if mode == 'priority':
                predict.side_effect = lambda rule, *args: ({'confidence': .6, 'threshold': .7,
                    'dual_threshold': {**trace, 'decision': 'unconfirmed'}} if rule.kind == 'ml'
                    else {'confidence': .1, 'threshold': .7})
                result = analyze([('body', '', 'A complete contextual assertion')], config)
                self.assertFalse(result['findings'])

    def test_missing_score_is_incomplete_not_successful_negative(self):
        from pipeline.grouped_detection import review_needed
        for state, expected in (("incomplete", True), ("negative", False), ("review", True)):
            self.assertEqual(review_needed({"trace": [{"coverage": "full", "windows": [
                {"state": state}]}]}), expected)

    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction', return_value={'confidence': .1, 'threshold': .7})
    def test_preparation_before_windows_keeps_original_for_local_rules(self, predict, _):
        group = {'title': 'Mixed', 'role': 'neural', 'mode': 'any', 'rules': ['e', 'm'], 'scope': 'document'}
        config = self.config(group)
        bucket = config['groups'][0]
        bucket['category']['id'] = 'semantic-preparation'
        bucket['rules'] = [r for r in bucket['rules'] if r['id'] in group['rules']]
        next(r for r in bucket['rules'] if r['id'] == 'e')['config'] = {
            'phrases': ['trackingmarker'], 'independent_detection': True}
        raw = 'Сообщение https://example.org/trackingmarker?token=' + 'a' * 20000 + '\nЦена 500 ₽ 😀'
        result = analyze([('body', '', raw)], config)
        self.assertEqual(predict.call_args.args[1], 'Сообщение\nЦена 500 ₽ 😀')
        self.assertTrue(any(hit['rule_id'] == 'e' for hit in result['findings']))
        self.assertEqual(result['trace'][0]['text_preparation']['removed_urls'], 1)

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.enabled", return_value=True)
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .2, "threshold": .7})
    def test_normalization_and_exclusions_are_rule_local(self, predict, enabled, models):
        group = {"title": "Models", "role": "neural", "mode": "any", "rules": ["h", "m"], "scope": "document"}
        config = self.config(group)
        config["settings"]["normalizer"] = {"enabled": True, "apply_neural": True, "sensitivity": "medium"}
        config["groups"][0]["category"]["id"] = "normalized-test"
        rules = config["groups"][0]["rules"]
        next(r for r in rules if r["id"] == "m")["config"] = {
            "exclude_phrases": ["медвед"], "ml_exclusion_mode": "input"}
        result = analyze([("body", "", "привет медвед бoмба")], config)
        observed = {call.args[0].kind: str(call.args[1]) for call in predict.call_args_list}
        self.assertEqual(observed["horizon"], "привет медвед бомба")
        self.assertEqual(observed["ml"], "привет        бомба")
        trace = [r for step in result["trace"] for window in step["windows"] for r in window.get("rules", []) if r["kind"] == "ml"]
        self.assertEqual(trace[0]["ml_exclusions"]["count"], 1)
        self.assertIn("mixed_script_or_digits", trace[0]["normalization"]["transforms"])

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .1})
    def test_numeric_table_skips_models(self, predict, _):
        result = analyze([("table", "table.csv", "123;456\n" * 100)], self.config(self.group()))
        predict.assert_not_called()
        self.assertIn("table_no_semantic_text", str(result["rule_checks"]))

    def group(self, **overrides):
        return {"title": "Models", "mode": "priority", "rules": ["h", "m"],
                "leader": "h", "supporter": "m", "upper": .85, "lower": .55,
                "support_threshold": .65, "strong_action": "review", "llm": True,
                "llm_threshold": .75, "llm_criterion": "Does the evidence meet the category?",
                **overrides}

    def config(self, *groups):
        rule_data = [("h", "horizon", {}), ("m", "ml", {}),
                     ("e", "keywords", {"phrases": ["marker", "взрыв"], "match_type": "word"})]
        return {"groups": [{"category": {"id": OFFICE_CATEGORY, "name": "Category", "base_risk": 95,
                                       "combination": {"groups": list(groups) if any(g.get("role") for g in groups)
                                           else threat_groups({"groups": groups}, [
                                               {"id": key, "kind": kind} for key, kind, _ in rule_data])}},
                            "rules": [{"id": key, "title": key, "kind": kind, "risk": 95, "config": config}
                                      for key, kind, config in rule_data]}], "settings": {}}

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .95})
    def test_context_and_neural_stages_work_for_ordinary_category(self, predict, _):
        context = {"title": "Context", "role": "context", "mode": "any", "context_only": True, "rules": ["e"]}
        neural = {"title": "Models", "role": "neural", "mode": "all", "rules": ["h", "m"]}
        config = self.config(context, neural)
        config["groups"][0]["category"]["id"] = "CUSTOM_generic"
        result = analyze([("body", "", "marker")], config)
        self.assertEqual({hit["rule_id"] for hit in result["findings"]}, {"h", "m"})
        self.assertEqual(predict.call_count, 2)
        predict.return_value = {"confidence": .1}
        self.assertFalse(analyze([("body", "", "marker")], config)["findings"])
        config["groups"][0]["rules"][-1]["config"]["independent_detection"] = True
        self.assertEqual({hit["rule_id"] for hit in analyze([("body", "", "marker")], config)["findings"]}, {"e"})

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_exact_only_category_needs_no_neural_worker(self, predict, _):
        config = self.config({"title": "Context", "role": "context", "mode": "any", "context_only": True, "rules": ["e"]})
        bucket = config["groups"][0]
        bucket["category"]["id"] = "CUSTOM_exact"
        bucket["rules"] = [bucket["rules"][-1]]
        self.assertFalse(analyze([("body", "", "marker")], config)["findings"])
        bucket["rules"][0]["config"]["independent_detection"] = True
        self.assertEqual(len(analyze([("body", "", "marker")], config)["findings"]), 1)
        predict.assert_not_called()

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .83, "threshold": .7})
    def test_document_group_keeps_body_scope_and_distinct_evidence(self, predict, _):
        from app.evidence import unique_findings

        group = {"title": "Mixed", "role": "neural", "mode": "all",
                 "rules": ["e", "m"], "scope": "document"}
        config = self.config(group)
        config["groups"][0]["category"]["id"] = "document-category"
        config["groups"][0]["rules"] = [r for r in config["groups"][0]["rules"] if r["id"] in group["rules"]]
        result = analyze([("subject", "", "marker"), ("body", "", "ordinary body")], config)
        self.assertEqual(result["findings"], [])
        self.assertEqual(predict.call_count, 1)
        result = analyze([("body", "", "ordinary body with marker")], config)
        hits = unique_findings(result["findings"])
        self.assertCountEqual([row["source"] for row in hits], ["custom-keywords", "custom-ml"])
        self.assertEqual(next(row["threshold"] for row in hits if row["source"] == "custom-ml"), .7)

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value=None)
    def test_window_budget_does_not_limit_exact_rules(self, predict, _):
        from pipeline.grouped_detection import MAX_TEXT

        group = {"title": "Mixed", "role": "neural", "mode": "any", "rules": ["e", "m"]}
        config = self.config(group)
        config["groups"][0]["category"]["id"] = "window-category"
        config["groups"][0]["rules"] = [r for r in config["groups"][0]["rules"] if r["id"] in group["rules"]]
        result = analyze([("body", "", "x " * (MAX_TEXT // 2 + 1) + "marker")], config)
        self.assertEqual([row["rule_id"] for row in result["findings"]], ["e"])
        self.assertGreater(result["findings"][0]["start"], MAX_TEXT)
        self.assertTrue(all(len(call.args[1]) < MAX_TEXT for call in predict.call_args_list))

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.call")
    def test_regex_receives_the_full_document(self, regex, _):
        body = "к" * 250_001 + "marker"
        regex.return_value = {"spans": [(250_001, 250_007)]}
        config = self.config({"title": "Regex", "role": "context", "mode": "any", "rules": ["e"],
                              "context_only": False})
        config["groups"][0]["category"]["id"] = "regex-category"
        config["groups"][0]["rules"] = [{"id": "e", "title": "Regex", "kind": "regex", "risk": 70,
                                          "config": {"pattern": "marker"}}]
        result = analyze([("body", "", body)], config)
        regex.assert_called_once_with("regex", body.encode(), "marker")
        self.assertEqual(result["findings"][0]["original_excerpt"], "marker")

    def test_strong_signal_and_optional_final_decision(self):
        group = validate_groups([self.group()], {"h", "m"})[0]
        self.assertEqual(priority_result(group, {"h": .2, "m": .9}), "disputed")
        self.assertEqual(priority_result(group, {"m": .9}), "review")
        self.assertEqual(priority_result(group, {"h": .85, "m": .8}), "confirmed")
        self.assertEqual(priority_result(group | {"llm": False, "strong_action": "incident"},
                                         {"h": .2, "m": .9}), "incident")
        self.assertEqual(priority_result(group | {"llm": False, "strong_action": "diagnostic"},
                                         {"h": .2, "m": .9}), "diagnostic")

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_context_is_diagnostic_and_models_run_without_keyword(self, predict, _):
        exact = {"title": "Exact", "mode": "any", "rules": ["e"]}
        config = self.config(exact, self.group())
        predict.return_value = {"confidence": .1}
        negative = analyze([("body", "", "взрыв бомбы конфетти на детском празднике")], config)
        self.assertEqual(negative["findings"], [])
        self.assertEqual(negative["trace"][0]["windows"][0]["state"], "diagnostic")
        self.assertEqual(predict.call_count, 2)
        predict.return_value = {"confidence": .95}
        positive = analyze([("body", "", "Synthetic benchmark content")], config)
        self.assertTrue(positive["findings"])
        self.assertEqual(predict.call_count, 4)

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value=None)
    def test_explicit_independent_rule_without_neural_confirmation(self, predict, _):
        config = self.config(self.group())
        exact = config["groups"][0]["rules"][-1]
        exact["config"]["independent_detection"] = True
        result = analyze([("body", "", "marker")], config)
        self.assertTrue(any(hit.get("confirmation") == "independent" for hit in result["findings"]))
        exact["config"]["independent_detection"] = False
        self.assertFalse(analyze([("body", "", "marker")], config)["findings"])

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_keyword_does_not_cancel_llm_dispute(self, predict, _):
        predict.side_effect = lambda rule, *args: {"confidence": {"h": .2, "m": .9}[rule.id]}
        result = analyze([("body", "", "marker")], self.config(self.group()))
        self.assertEqual(result["findings"], [])
        self.assertEqual(len(result["disputes"]), 1)

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_large_attachment_without_keyword_still_checked(self, predict, _):
        predict.return_value = {"confidence": .1}
        result = analyze([("table", "table.xlsx", "".join(f"normal row {i}\n" for i in range(1000)))], self.config(self.group()))
        self.assertEqual(predict.call_count, 4)  # two windows, two models
        self.assertEqual(result["findings"], [])
        neural = next(step for step in result["trace"] if step.get("role") == "neural")
        self.assertEqual(neural["coverage"], "targeted")
        self.assertEqual(neural["windows_selected"], 2)
        self.assertGreater(neural["windows_total"], 2)

    @patch("pipeline.grouped_detection.model_window_limit", return_value=3)
    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .1})
    def test_large_pdf_sampled_negative_is_incomplete(self, predict, _, __):
        result = analyze([("attachment", "large.pdf", "ordinary document row\n" * 1000)],
                         self.config(self.group()))
        neural = next(step for step in result["trace"] if step.get("role") == "neural")
        self.assertEqual(neural["coverage"], "incomplete")
        self.assertEqual(neural["reason_code"], "attachment_sampling")
        self.assertLessEqual(neural["windows_selected"], 3)
        self.assertLessEqual(predict.call_count, 6)
        self.assertEqual(result["findings"], [])

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_low_confidence_ocr_is_never_passed_to_model(self, predict, _):
        config = self.config(self.group())
        config["attachment_ocr"] = {"scan": {"ocr": [{"engine": "rapidocr", "blocks": [
            {"text": "garbled", "confidence": .2}, {"text": "readable", "confidence": .95}]}]}}
        predict.return_value = {"confidence": .1}
        result = analyze([("scan", "scan.png", "garbled\nreadable")], config)
        self.assertTrue(predict.called)
        self.assertTrue(all("garbled" not in call.args[1] for call in predict.call_args_list))
        self.assertEqual(result["findings"], [])
        trace = result["trace"]
        self.assertTrue(trace)
        self.assertTrue(all(step["coverage"] == "incomplete" and step["ocr"]["skipped"] == 1 for step in trace))
        predict.reset_mock()
        result = analyze([("scan", "scan.png", "garbled")], config={
            **config, "attachment_ocr": {"scan": {"ocr": [{"blocks": [
                {"text": "garbled", "confidence": .2}]}]}},
        })
        predict.assert_not_called()
        self.assertTrue(result["rule_checks"])
        self.assertTrue(all(row["status"] == "incomplete" and row["reason_code"] == "ocr_quality_coverage"
                            for row in result["rule_checks"]))

    def test_ocr_preserves_native_text_and_empty_scan(self):
        details = {"ocr": [{"engine": "tesseract", "blocks": [
            {"text": "bad", "confidence": .2}, {"text": "good", "confidence": .9}]}]}
        filtered, stats = filter_ocr_text("native\nbad good", details)
        self.assertEqual(filtered, "native\n    good")
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(filter_ocr_text("", {"ocr": [{"blocks": []}]})[0], "")

    def test_ocr_duplicate_native_text_and_unverified_legacy_image(self):
        details = {"ocr": [{"engine": "rapidocr", "blocks": [{"text": "same text", "confidence": .2}]}]}
        text, metadata = filter_ocr_text("same text\nsame text", details, "scan.pdf")
        self.assertEqual(text, "")
        self.assertEqual(metadata["reason"], "ocr_alignment_unknown")
        self.assertEqual(filter_ocr_text("legacy OCR", {}, "scan.png")[0], "")
        self.assertEqual(filter_ocr_text("native text", {}, "letter.pdf"), ("native text", None))

    @patch("pipeline.grouped_detection.MAX_DISPUTES", 1)
    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_strong_dispute_has_priority_within_arbitration_budget(self, predict, _):
        predict.side_effect = lambda rule, text, *a: {
            "confidence": (.92 if text == "stronger" else .62) if rule.id == "h" else .1}
        result = analyze([("subject", "", "weaker"), ("body", "", "stronger")], self.config(self.group()))
        self.assertEqual([item["document_id"] for item in result["disputes"]], ["body"])
        self.assertTrue(any(step.get("document_id") == "subject" and step["coverage"] == "incomplete"
                            for step in result["trace"]))

    def test_requires_active_neural_rules_but_not_llm(self):
        rows = [{"id": "e", "kind": "keywords", "enabled": True}]
        with self.assertRaises(ValueError):
            validate_threat_groups(threat_groups({}, rows), rows)
        rows += [{"id": "h", "kind": "horizon", "enabled": True},
                 {"id": "m", "kind": "ml", "enabled": True}]
        draft = threat_groups({"groups": [self.group()]}, rows)
        draft[1]["llm_model"] = "previous-model"
        saved = validate_threat_groups(draft, rows)[1]
        self.assertEqual(saved["llm_model"], "")
        self.assertTrue(saved["llm"])
        for supporter in (draft[1]["leader"], []):
            draft[1]["supporter"] = supporter
            with self.assertRaises(ValueError):
                validate_threat_groups(draft, rows)

    @patch("pipeline.grouped_detection.persist")
    @patch("pipeline.llm_control.active", return_value=False)
    @patch("pipeline.llm_control.configuration", return_value={})
    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    @patch("pipeline.grouped_detection.read_inputs")
    def test_priority_decisions_without_llm(self, inputs, predict, models, config, active, persist):
        from types import SimpleNamespace
        from pipeline.grouped_detection import run

        parts = [("body", "", "Synthetic benchmark content")]
        inputs.return_value = parts, self.config(self.group()), []
        for scores, state in (((.9, .8), "confirmed"), ((.1, .2), "negative"), ((.9, .2), "review")):
            with self.subTest(state=state):
                predict.side_effect = [{"confidence": score} for score in scores]
                run(SimpleNamespace(payload={}))
                result = persist.call_args.args[1]
                step = result["trace"][-1]
                window = step["windows"][0]
                self.assertEqual(result["disputes"], [])
                self.assertEqual(window["state"], state)
                self.assertEqual(bool(result["findings"]), state == "confirmed")
                self.assertEqual(step["coverage"], "incomplete" if state == "review" else "full")
                if state == "review":
                    self.assertEqual(window["llm"]["status"], "skipped")
                else:
                    self.assertNotIn("llm", window)

    @patch("pipeline.grouped_detection.ml_models", return_value={})
    @patch("pipeline.grouped_detection.local_prediction")
    def test_scores_from_different_documents_do_not_confirm_each_other(self, predict, _):
        predict.side_effect = lambda rule, text, *a: {
            "confidence": .95 if (rule.id, text) in {("h", "one"), ("m", "two")} else .1}
        result = analyze([("body", "", "one"), ("attachment", "x.docx", "two")],
                         self.config(self.group()))
        self.assertEqual(len(result["disputes"]), 2)
        self.assertEqual(result["findings"], [])


class GroupedTrialTests(TestCase):
    def test_direct_llm_preserves_all_omission_without_hiding_llm_failure(self):
        from pipeline.grouped_detection import review_needed
        from app.check_diagnostics import execution_diagnostics
        from pipeline.grouped_detection import adjudicate, run
        from pipeline.models import WorkItem
        from pipeline.services import claim, enqueue
        from records.models import Category, CategoryRule

        rules = [dict(id='m', title='ML', kind='ml', risk=50,
                      config={'ml_exclusion_mode': 'input', 'exclude_phrases': ['marker']}),
                 dict(id='l', title='LLM', kind='llm', risk=50,
                      config={'criterion': 'Synthetic criterion', 'min_confidence': .75})]
        group = dict(title='ALL', role='neural', mode='all', scope='document', rules=['m', 'l'])
        category = Category.objects.create(pk='omission', name='Omission', mode='custom',
                                           combination={'groups': [group]})
        for rule in rules:
            CategoryRule.objects.create(category=category, **rule)
        config = {'groups': [{'category': {'id': category.pk, 'name': category.name,
                   'combination': category.combination}, 'rules': rules}], 'settings': {}}
        options = dict(enabled=True, max_chars=8000, timeout_seconds=30, model='configured')
        for score in (.9, None):
            with self.subTest(score=score):
                job = enqueue('analysis.grouped', {'configuration': config,
                    'trial': {'allow_llm': True, 'sender': '', 'recipients': [],
                              'internal_domains': '', 'policies': []},
                    'parts': [['body', '', 'marker']]}, f'all-omission:{score}')
                with (patch('pipeline.grouped_detection.ml_models', return_value={}),
                      patch('pipeline.grouped_detection.enabled', return_value=True),
                      patch('pipeline.llm_control.configuration', return_value=options),
                      patch('pipeline.llm_control.active', return_value=True),
                      patch('pipeline.llm_control.current_matches', return_value=True),
                      patch('app.llm_analyzer.score_rules', return_value=(
                          {'l': {'confidence': score, 'model': 'configured'}} if score is not None else {},
                          [] if score is not None else ['llm_unavailable']))):
                    run(claim(job.pk, 'test'))
                    job.refresh_from_db()
                    final = WorkItem.objects.get(pk=job.output['next_job'])
                    adjudicate(claim(final.pk, 'test'))
                    final.refresh_from_db()
                self.assertFalse(final.output['decision']['incident'])
                self.assertEqual(review_needed(final.output), score is None)
                self.assertEqual(bool(execution_diagnostics({'grouped_detection': final.output})['errors']),
                                 score is None)

    def test_independent_match_still_requires_an_applicable_policy(self):
        from pipeline.evidence import configuration
        from pipeline.models import WorkItem
        from pipeline.services import claim, enqueue
        from pipeline.grouped_detection import run
        from policy_engine.service import evaluate, request_evaluation
        from records.models import Blob, Category, CategoryRule, Content, Incident, MailEvent, Message, Policy

        category = Category.objects.create(pk="standalone-test", name="Standalone", mode="custom")
        exact = CategoryRule.objects.create(category=category, kind="keywords", title="Exact",
                                            config={"phrases": ["token"], "independent_detection": True})
        other = CategoryRule.objects.create(category=category, kind="keywords", title="Confirmation",
                                            config={"phrases": ["confirm"]})
        category.combination = {"groups": [{"title": "AND", "mode": "all", "rules": [exact.pk, other.pk]}]}
        category.save(update_fields=["combination"])
        original = Blob.objects.create(sha="c" * 64, data=b"token", size=5)
        content = Content.objects.create(normalized_sha="d" * 64, text="token", analysis={
            "semantic_body_length": 5, "configuration_snapshot": configuration(), "findings": [],
            "analysis_generation": "synthetic", "grouped_detection_pending": True})
        message = Message.objects.create(original_sha_ref=original, content=content, format="eml", status="ANALYZED")
        MailEvent.objects.create(message=message, source="test", source_key="independent-policy")
        policy = Policy.objects.create(name="Standalone guard", enabled=True, shadow=True,
                                       conditions={"categories": [category.pk], "min_risk": 95})
        job = enqueue("analysis.grouped", {"message_id": message.pk, "content_id": content.pk}, "independent-test")
        run(claim(job.pk, "test"))
        message.refresh_from_db()
        findings = message.content.analysis["findings"]
        self.assertEqual([(h["rule_id"], h["confirmation"]) for h in findings], [(exact.pk, "independent")])
        evaluation = WorkItem.objects.get(kind="policy.evaluate", payload__message_id=message.pk)
        evaluate(claim(evaluation.pk, "test"))
        self.assertFalse(Incident.objects.filter(message=message).exists())
        policy.shadow = False
        policy.save(update_fields=["shadow"])
        evaluate(claim(request_evaluation(message.pk, "risk").pk, "test"))
        self.assertFalse(Incident.objects.filter(message=message).exists())
        policy.conditions["min_risk"] = 60
        policy.save(update_fields=["conditions"])
        evaluate(claim(request_evaluation(message.pk, "applicable").pk, "test"))
        self.assertTrue(Incident.objects.filter(message=message, policy=policy).exists())

    def test_editor_posts_unsaved_settings_with_uploaded_and_saved_mail(self):
        import json
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.urls import reverse
        from identity.models import User
        from app.mail import parse_mail
        from pipeline.models import WorkItem
        from pipeline.services import claim
        from policy_engine.group_pages import prepare_trial
        from records.models import Blob, Category, CategoryRule, Content, Message

        user = User.objects.create_user("rule-editor", role="admin", originals=True)
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()
        category = Category.objects.create(pk=OFFICE_CATEGORY, name="Synthetic threat", mode="custom",
                                           mail_directions=["INBOUND"])
        for key, kind in (("h", "horizon"), ("m", "ml")):
            CategoryRule.objects.create(pk=key, category=category, title=key, kind=kind)
        stored = {"groups": [
            {"title": "Context", "role": "context", "mode": "any", "context_only": True, "rules": []},
            {"title": "Models", "role": "neural", "mode": "any", "rules": ["h", "m"]},
        ]}
        category.combination = stored
        category.save(update_fields=["combination"])
        url = reverse("category-groups", args=[category.pk])
        raw = b"From: employee@corp.test\r\nTo: peer@corp.test\r\nBcc: hidden@outside.test\r\nSubject: Synthetic\r\n\r\nBody"
        parsed = parse_mail(raw)
        parsed.pop("attachments")
        blob = Blob.objects.create(sha="a" * 64, data=raw, size=len(raw))
        content = Content.objects.create(normalized_sha="b" * 64, text="Body",
                                         analysis={"semantic_body_length": 4, "findings": []})
        saved = Message.objects.create(original_sha_ref=blob, content=content, status="ANALYZED", format="eml",
                                       sender="partner@outside.test", recipients=["employee@corp.test"])
        with patch("pipeline.llm_control.active", return_value=False), patch(
            "pipeline.grouped_detection.enabled", return_value=True
        ), self.settings(MICE_INTERNAL_DOMAINS="corp.test"):
            response = self.client.get(url, HTTP_HX_REQUEST="true", follow=True)
            self.assertContains(response, "/mice/rule_groups.js")
            self.assertContains(response, "data-group-embedded")
            self.assertContains(response, 'id="category-trial-form" method="post"')
            self.assertContains(response, 'target="_blank" enctype="multipart/form-data" hx-boost="false"')
            self.assertContains(response, 'name="mail" form="category-trial-form"')
            self.assertContains(response, '<select data-trial-picker name="message" form="category-trial-form"')
            self.assertEqual(response.context["category_initial_tab"], "groups")
            draft = json.loads(response.context["initial_groups_json"])
            self.assertEqual(draft[1]["mode"], "any")
            draft[1].update(GroupedDetectionTests().group(lower=.42))
            for invalid, message in (("", "Настройки групп не переданы"), ("{", "Не удалось прочитать настройки групп")):
                response = self.client.post(url, {"action": "trial", "groups": invalid})
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.context["error"])
            response = self.client.post(url, {"action": "trial", "groups": json.dumps(draft),
                "mail": SimpleUploadedFile("test.eml", raw)})
            self.assertEqual(response.status_code, 302)
            job = WorkItem.objects.get(kind="analysis.group_trial")
            self.assertEqual(job.payload["configuration"]["groups"][0]["category"]["combination"]["groups"][1]["lower"], .42)
            self.assertFalse(job.payload["trial"]["allow_llm"])
            with patch("pipeline.parser_client.call", return_value={
                "parsed": parsed, "attachments": [], "text": "Body",
                "evidence": {"version": "test", "findings": [], "engine_errors": [], "skipped_checks": []},
            }):
                prepare_trial(claim(job.pk, "test"))
            uploaded = WorkItem.objects.get(kind="analysis.grouped")
            self.assertEqual(uploaded.payload["configuration"]["mail_direction"], "OUTBOUND")
            response = self.client.post(url, {"action": "trial", "groups": json.dumps(draft), "message": saved.pk})
            self.assertEqual(response.status_code, 302)
            job = WorkItem.objects.get(kind="neural.grouped")
            self.assertEqual(job.payload["configuration"]["mail_direction"], "INBOUND")
            self.assertIn(["body", "", "Body"], job.payload["parts"])
            self.assertEqual(job.payload["configuration"]["groups"][0]["category"]["combination"]["groups"][1]["lower"], .42)
            saved.refresh_from_db()
            self.assertEqual(saved.content_id, content.pk)
            self.assertEqual(saved.status, "ANALYZED")
            category.refresh_from_db()
            self.assertEqual(category.combination, stored)
            response = self.client.post(url, {"action": "save", "groups": json.dumps(draft)})
            self.assertEqual(response.status_code, 302)
        category.refresh_from_db()
        self.assertEqual(category.combination["groups"][1]["lower"], .42)

    def test_configured_llm_can_accept_or_reject_a_dispute_without_updating_mail(self):
        from pipeline.grouped_detection import adjudicate, run
        from pipeline.models import WorkItem
        from pipeline.services import claim, enqueue
        from records.models import Category, CategoryRule, Incident, Message

        group = GroupedDetectionTests().group(llm_model="previous-model")
        Category.objects.create(pk=OFFICE_CATEGORY, name="Threat", mode="custom",
                                combination={"groups": [group]})
        for key, kind in (("h", "horizon"), ("m", "ml")):
            CategoryRule.objects.create(pk=key, category_id=OFFICE_CATEGORY, title=key, kind=kind)
        config = GroupedDetectionTests().config(group)
        policy = {"id": "test", "name": "Threat", "enabled": True, "archived": False,
                  "shadow": False, "conditions": {"categories": [OFFICE_CATEGORY]}}
        options = {"enabled": True, "max_chars": 8000, "timeout_seconds": 30, "model": "configured"}
        for score, limit, expected in ((.9, 8000, True), (.1, 8000, False), (None, 8000, False), (.9, 10, False)):
            with self.subTest(score=score, limit=limit):
                first = enqueue("neural.grouped", {"configuration": config,
                    "trial": {"allow_llm": True, "sender": "", "recipients": [],
                              "internal_domains": "", "policies": [policy]},
                    "parts": [["body", "", "Synthetic benchmark content"]]}, f"test-trial:{score}:{limit}")
                with (patch("pipeline.grouped_detection.ml_models", return_value={}),
                      patch("pipeline.grouped_detection.local_prediction", side_effect=lambda r, *a: {
                          "confidence": .2 if r.id == "h" else .9, "threshold": .7}),
                      patch("pipeline.llm_control.configuration", return_value={**options, "max_chars": limit}),
                      patch("pipeline.llm_control.active", return_value=True),
                      patch("pipeline.llm_control.current_matches", return_value=True),
                      patch("app.llm_analyzer.score_rules", return_value=(
                          {"0": {"confidence": score, "model": "configured"}} if score is not None else {},
                          [] if score is not None else ["llm_unavailable"])) as llm):
                    run(claim(first.pk, "test"))
                    first.refresh_from_db()
                    final = WorkItem.objects.get(pk=first.output["next_job"])
                    adjudicate(claim(final.pk, "test"))
                    final.refresh_from_db()
                self.assertEqual(final.output["decision"]["incident"], expected)
                self.assertEqual(final.output["decision"]["review"], score is None or limit == 10)
                self.assertEqual(llm.call_count, int(limit != 10))
                self.assertNotIn("parts", final.payload)
        self.assertFalse(Incident.objects.exists())
        self.assertFalse(Message.objects.exists())


    def test_priority_direct_llm_and_final_arbitration_share_the_existing_worker(self):
        from pipeline.grouped_detection import adjudicate, run
        from pipeline.models import WorkItem
        from pipeline.services import claim, enqueue
        from records.models import Category, CategoryRule

        horizon_config = {"positive_hypotheses": ["Synthetic category"]}
        llm_config = {"criterion": "Synthetic direct criterion", "min_confidence": .75}
        rules = [{"id": key, "title": key, "kind": kind, "risk": 95, "config": options}
                 for key, kind, options in (("l", "llm", llm_config), ("h", "horizon", horizon_config))]
        source_group = GroupedDetectionTests().group(
            rules=["l", "h"], leader="l", supporter="h", llm_model="configured")
        groups = threat_groups({"groups": [source_group]}, rules)
        category = Category.objects.create(pk=OFFICE_CATEGORY, name="Synthetic stages", mode="custom",
                                           combination={"groups": groups})
        for row in rules:
            CategoryRule.objects.create(category=category, **row)
        config = {"groups": [{"category": {"id": category.pk, "name": category.name,
                  "combination": category.combination}, "rules": rules}], "settings": {}}
        trial = {"allow_llm": True, "sender": "", "recipients": [], "internal_domains": "",
                 "policies": [{"id": "test", "name": "Test", "enabled": True, "archived": False,
                               "shadow": False, "conditions": {"categories": [category.pk]}}]}
        options = {"enabled": True, "max_chars": 8000, "timeout_seconds": 30, "model": "configured"}
        job = enqueue("neural.grouped", {"configuration": config, "trial": trial,
                      "parts": [["body", "", "Synthetic benchmark content"]]}, "priority-direct")
        with (patch("pipeline.grouped_detection.ml_models", return_value={}),
              patch("pipeline.grouped_detection.local_prediction", return_value={"confidence": .2}),
              patch("pipeline.llm_control.configuration", return_value=options),
              patch("pipeline.llm_control.active", return_value=True),
              patch("pipeline.llm_control.current_matches", return_value=True),
              patch("app.llm_analyzer.score_rules", side_effect=[
                  ({"l": {"confidence": .9, "model": "configured"}}, []),
                  ({"0": {"confidence": .1, "model": "configured"}}, []),
              ]) as score):
            run(claim(job.pk, "test"))
            job.refresh_from_db()
            end = WorkItem.objects.get(pk=job.output["next_job"])
            adjudicate(claim(end.pk, "test"))
            end.refresh_from_db()
        self.assertEqual(score.call_count, 2)
        self.assertEqual(end.output["trace"][-1]["windows"][0]["state"], "llm_rejected")
        self.assertFalse(end.output["decision"]["incident"])

    def test_direct_llm_only_uses_existing_worker_and_can_detect(self):
        from pipeline.grouped_detection import adjudicate, run
        from pipeline.models import WorkItem
        from pipeline.services import claim, enqueue
        from records.models import Category, CategoryRule
        rule_config = {"criterion": "Synthetic detection criterion", "min_confidence": .75}
        rule = {"id": "l", "title": "LLM", "kind": "llm", "risk": 95, "config": rule_config}
        groups = threat_groups({}, [rule])
        category = {"id": OFFICE_CATEGORY, "name": "Threat", "base_risk": 95,
                    "combination": {"groups": groups}}
        Category.objects.create(pk=OFFICE_CATEGORY, name="Threat", mode="custom",
                                combination=category["combination"])
        CategoryRule.objects.create(pk="l", category_id=OFFICE_CATEGORY, title="LLM",
                                    kind="llm", config=rule_config)
        config = {"groups": [{"category": category, "rules": [rule]}], "settings": {}}
        policy = {"id": "test", "name": "Threat", "enabled": True, "archived": False,
                  "shadow": False, "conditions": {"categories": [OFFICE_CATEGORY]}}
        options = {"enabled": True, "max_chars": 8000, "timeout_seconds": 30, "model": "configured"}
        for score in (.9, .1, None):
            with self.subTest(score=score):
                first = enqueue("analysis.grouped", {"configuration": config,
                    "trial": {"allow_llm": True, "sender": "", "recipients": [],
                              "internal_domains": "", "policies": [policy]},
                    "parts": [["body", "", "Synthetic benchmark content"]]}, f"direct-trial:{score}")
                with (patch("pipeline.grouped_detection.ml_models", return_value={}),
                      patch("pipeline.llm_control.configuration", return_value=options),
                      patch("pipeline.llm_control.active", return_value=True),
                      patch("pipeline.llm_control.current_matches", return_value=True),
                      patch("app.llm_analyzer.score_rules", return_value=(
                          {"l": {"confidence": score, "model": "configured"}} if score is not None else {},
                          [] if score is not None else ["llm_unavailable"]))):
                    run(claim(first.pk, "test"))
                    first.refresh_from_db()
                    final = WorkItem.objects.get(pk=first.output["next_job"])
                    adjudicate(claim(final.pk, "test"))
                    final.refresh_from_db()
                self.assertEqual(final.output["decision"]["incident"], score == .9)
                self.assertEqual(final.output["decision"]["review"], score is None)
