from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from contextlib import ExitStack, nullcontext

from django.test import SimpleTestCase

from pipeline.inference import enabled, route


class InferenceRoutingTests(SimpleTestCase):
    def test_database_disabled_ml_does_not_dispatch_with_deployment_enabled(self):
        message = SimpleNamespace(pk="message", content_id="content", content=SimpleNamespace(
            analysis={"configuration_snapshot": {"settings": {"detectors": {"ml": False}}}}))
        with (patch.dict("os.environ", {"MICE_ML_INFERENCE_ENABLED": "true"}, clear=True),
              patch("pipeline.inference.enqueue") as enqueue,
              patch("pipeline.inference.MLModel.objects") as models,
              patch("policy_engine.service.request_evaluation") as evaluate):
            route(message, "disabled")
        enqueue.assert_not_called()
        models.assert_not_called()
        evaluate.assert_called_once_with("message", "disabled")

    def check_ml_completion(self, llm_current):
        from pipeline.inference import run

        source = SimpleNamespace(pk="source", text="synthetic", analysis={}, version="1")
        content = SimpleNamespace(pk="result")
        message = MagicMock(pk="message", content_id="source")
        snapshot = {"models": [], "categories": [], "llm_rule_contract": 1,
                    "settings": {"llm_analyzer": {"enabled": True}}}
        job = SimpleNamespace(pk="job", token="token", kind="neural.infer",
                              payload={"message_id": "message", "content_id": "source", "snapshot": snapshot})
        calls = MagicMock()
        with ExitStack() as stack:
            stack.enter_context(patch("pipeline.inference.enabled", return_value=False))
            stack.enter_context(patch("pipeline.inference.transaction.atomic", side_effect=nullcontext))
            stack.enter_context(patch("pipeline.inference.locked_current"))
            contents = stack.enter_context(patch("pipeline.inference.Content.objects"))
            contents.get.return_value = source
            contents.get_or_create.return_value = (content, True)
            messages = stack.enter_context(patch("pipeline.inference.Message.objects"))
            messages.select_for_update.return_value.get.return_value = message
            evaluate = stack.enter_context(patch("policy_engine.service.request_evaluation"))
            enqueue = stack.enter_context(patch("pipeline.inference.enqueue"))
            enqueue.return_value = SimpleNamespace(pk="llm-job")
            evaluate.return_value = SimpleNamespace(pk="policy-job")
            current = stack.enter_context(patch("pipeline.llm_control.current_matches", return_value=llm_current))
            stack.enter_context(patch("pipeline.inference.finish"))
            calls.attach_mock(evaluate, "evaluate")
            calls.attach_mock(enqueue, "enqueue")
            run(job)
            evaluate.assert_called_once_with("message", "inference:job")
            current.assert_called_once_with(snapshot["settings"]["llm_analyzer"])
            if llm_current:
                self.assertEqual([call[0] for call in calls.mock_calls], ["evaluate", "enqueue"])
                self.assertEqual(enqueue.call_args.args[0], "llm.infer")
            else:
                enqueue.assert_not_called()

    def test_ml_evaluates_policies_before_optional_llm(self):
        self.check_ml_completion(True)

    def test_llm_disabled_after_ml_dispatch_does_not_enqueue(self):
        self.check_ml_completion(False)

    def test_empty_ocr_document_is_recorded_without_ml_error_or_subject_prediction(self):
        from pipeline.inference import run
        source = SimpleNamespace(pk='source', text='body', analysis={}, version='1')
        message = MagicMock(pk='message', content_id='source')
        job = SimpleNamespace(pk='job', token='token', kind='neural.infer', payload={
            'message_id': 'message', 'content_id': 'source',
            'snapshot': {'models': [], 'categories': []}})
        with ExitStack() as stack:
            stack.enter_context(patch('pipeline.inference.enabled', return_value=True))
            stack.enter_context(patch('pipeline.inference.transaction.atomic', side_effect=nullcontext))
            stack.enter_context(patch('pipeline.inference.locked_current'))
            contents = stack.enter_context(patch('pipeline.inference.Content.objects'))
            contents.get.return_value = source
            contents.get_or_create.return_value = (SimpleNamespace(pk='new'), True)
            messages = stack.enter_context(patch('pipeline.inference.Message.objects'))
            messages.select_for_update.return_value.get.return_value = message
            stack.enter_context(patch('pipeline.semantic_detection.documents', return_value=[('image', 'logo.png', '  ')]))
            infer = stack.enter_context(patch('app.ml_runtime.infer_models'))
            stack.enter_context(patch('policy_engine.service.request_evaluation'))
            stack.enter_context(patch('pipeline.inference.finish'))
            run(job)
        infer.assert_not_called()
        analysis = contents.get_or_create.call_args.kwargs['defaults']['analysis']
        self.assertEqual(analysis['ml_skipped_documents'], [
            {'document_id': 'image', 'filename': 'logo.png', 'reason': 'no_extracted_text'}])
        self.assertEqual(analysis['engine_errors'], [])

    def test_original_any_all_category_semantics_with_ml(self):
        from app.categories import evaluate_groups

        category = SimpleNamespace(id="custom", mode="custom", match_mode="all")
        rules = [SimpleNamespace(id="keyword", kind="keywords", title="keyword", risk=50,
                                 config={"phrases": ["secret"]}),
                 SimpleNamespace(id="ml", kind="ml", title="classifier", risk=50, config={"min_confidence": .7})]
        groups = [{"category": category, "rules": rules}]
        scores = {"custom": {"matched": True, "confidence": .9}}
        self.assertEqual(len(evaluate_groups(groups, "secret", ml_scores=scores)), 2)
        self.assertEqual(evaluate_groups(groups, "public", ml_scores=scores), [])
        category.match_mode = "any"
        self.assertEqual(len(evaluate_groups(groups, "public", ml_scores=scores)), 1)
        category.match_mode = "all"
        self.assertEqual(evaluate_groups(groups, "secret", ml_scores=scores, available_engines={"keywords"}), [])

    def test_disabled_default_does_not_dispatch_optional_work(self):
        with patch.dict("os.environ", {}, clear=True), patch("policy_engine.service.request_evaluation") as evaluate:
            self.assertFalse(enabled("ml"))
            self.assertFalse(enabled("llm"))
            route(SimpleNamespace(pk="message", content_id="content"), "key")
            evaluate.assert_called_once_with("message", "key")

    def test_explicit_ml_gate_routes_id_only_durable_work(self):
        with patch.dict("os.environ", {"MICE_ML_INFERENCE_ENABLED": "true"}, clear=True), patch('policy_engine.service.request_evaluation') as evaluate, patch("pipeline.inference.enqueue") as enqueue, patch("pipeline.inference.MLModel.objects") as models, patch("pipeline.inference.Setting.objects") as settings, patch("records.models.Category.objects") as categories:
            models.filter.return_value.defer.return_value.order_by.return_value.iterator.return_value = []
            settings.filter.return_value = []
            categories.filter.return_value.values.return_value = []
            route(SimpleNamespace(pk="message", content_id="content"), "key")
            evaluate.assert_called_once_with('message','before-inference:key')
            enqueue.assert_called_once_with("ml.infer", {"message_id": "message", "content_id": "content", "snapshot": {"models": [], "settings": {}, "categories": []}}, "inference:key")

    def test_explicit_inactive_models_are_frozen_without_publishing(self):
        import hashlib
        raw = b'fixture'
        sha = hashlib.sha256(raw).hexdigest()
        rule = dict(id='selected-rule', kind='ml', config={'model_sha256': sha})
        message = SimpleNamespace(pk='message', content_id='content', subject='Тема',
            content=SimpleNamespace(analysis={'configuration_snapshot': {'groups': [{'rules': [rule]}]}}))
        row = SimpleNamespace(pk='model', artifact_sha256=sha, artifact_size=len(raw), engine='setfit', category_id='custom', metrics={}, active=False, eligible=True)
        with patch.dict('os.environ', {'MICE_ML_INFERENCE_ENABLED': 'true'}, clear=True), patch('policy_engine.service.request_evaluation'), patch('pipeline.inference.enqueue') as enqueue, patch('pipeline.inference.MLModel.objects') as models, patch('pipeline.inference.Setting.objects') as settings, patch('records.models.Category.objects') as categories, patch('pipeline.inference.InferenceArtifact.objects') as artifacts:
            models.filter.return_value.defer.return_value.order_by.return_value.iterator.return_value = [row]
            settings.filter.return_value = []
            categories.filter.return_value.values.return_value = []
            route(message, 'frozen')
        self.assertEqual(enqueue.call_args.args[0], 'neural.infer')
        snapshot = enqueue.call_args.args[1]['snapshot']
        self.assertEqual(snapshot['ml_rules'], [rule])
        self.assertEqual(snapshot['subject'], 'Тема')
        self.assertFalse(snapshot['models'][0]['active'])
        artifacts.get_or_create.assert_not_called()
        self.assertEqual(snapshot['models'][0]['artifact_size'], len(raw))

    def test_missing_selected_model_is_recorded_not_silently_ignored(self):
        rule = dict(id='selected-rule', kind='ml', config={'model_sha256': 'a'*64})
        message = SimpleNamespace(pk='message', content_id='content',
            content=SimpleNamespace(analysis={'configuration_snapshot': {'groups': [{'rules': [rule]}]}}))
        with patch.dict('os.environ', {'MICE_ML_INFERENCE_ENABLED': 'true'}, clear=True), patch('policy_engine.service.request_evaluation'), patch('pipeline.inference.enqueue') as enqueue, patch('pipeline.inference.MLModel.objects') as models, patch('pipeline.inference.Setting.objects') as settings, patch('records.models.Category.objects') as categories:
            models.filter.return_value.defer.return_value.order_by.return_value.iterator.return_value = []
            settings.filter.return_value = []
            categories.filter.return_value.values.return_value = []
            route(message, 'missing')
        self.assertEqual(enqueue.call_args.args[1]['snapshot']['missing_models'], ['a'*64])