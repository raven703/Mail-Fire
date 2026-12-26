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

    def test_empty_ocr_document_is_recorded_without_ml_error_or_subject_prediction(self):
        from pipeline.inference import run
        source = SimpleNamespace(pk='source', text='body', analysis={}, version='1')
        message = MagicMock(pk='message', content_id='source')
        message.subject = ''
        message.content = source
        source.analysis['body_representations'] = [{'kind': 'plain', 'text': 'body'}]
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
            messages.get.return_value = message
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
        from tests.category_detection_oracle import evaluate_groups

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
            route(SimpleNamespace(pk="message", content_id="content", content=SimpleNamespace(analysis={})), "key")
            evaluate.assert_called_once_with("message", "key")

    @patch.dict("os.environ", {"MICE_ML_INFERENCE_ENABLED": "true"}, clear=True)
    @patch("pipeline.inference.MLModel.objects")
    @patch("pipeline.inference.enqueue")
    @patch("policy_engine.service.request_evaluation")
    def test_standalone_worker_loads_only_assigned_models(self, evaluate, enqueue, models):
        sha = "a" * 64
        model = SimpleNamespace(pk="model", engine="tfidf", category_id=None, metrics={}, active=False,
                                artifact_sha256=sha, eligible=True, artifact_size=4, inference_config={})
        models.filter.return_value.defer.return_value.order_by.return_value.iterator.return_value = [model]
        def bucket(key, assigned):
            return {"category": {"id": key, "mode": "builtin"},
                    "rules": [{"kind": "ml", "config": {"legacy_standalone": True, "model_sha256": assigned}}]}
        configuration = {"explicit_ml_bindings": True, "groups": [bucket("A", sha), bucket("B", "b"*64)],
                         "inactive_categories": ["B"]}
        message = SimpleNamespace(pk="m", content_id="c", content=SimpleNamespace(
            analysis={"configuration_snapshot": configuration}))
        route(message, "explicit")
        self.assertEqual(list(models.filter.call_args.kwargs["artifact_sha256__in"]), [sha])
        self.assertEqual(enqueue.call_args.args[0], "ml.infer")
        self.assertEqual(enqueue.call_args.args[1]["snapshot"]["bindings"], {"model": ["A"]})

    @patch.dict("os.environ", {"MICE_ML_INFERENCE_ENABLED": "true"}, clear=True)
    @patch("pipeline.inference.MLModel.objects")
    @patch("pipeline.inference.enqueue")
    @patch("policy_engine.service.request_evaluation")
    def test_custom_bound_models_use_only_the_grouped_worker(self, evaluate, enqueue, models):
        rule = {"id": "selected", "kind": "ml", "config": {"model_sha256": "a" * 64}}
        category = {"id": "custom", "mode": "custom", "combination": {
            "groups": [{"role": "neural", "title": "ML", "mode": "any", "rules": ["selected"]}]}}
        message = SimpleNamespace(pk="message", content_id="content", content=SimpleNamespace(
            analysis={"configuration_snapshot": {"groups": [{"category": category, "rules": [rule]}]}}))
        route(message, "key")
        enqueue.assert_called_once_with("neural.grouped", {"message_id": "message", "content_id": "content"},
                                        "grouped:key", max_attempts=1)
        evaluate.assert_not_called()  # Wait for the grouped decision; no raw candidate bypass.
