from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from pipeline.models import WorkItem
from policy_engine.models import AnalysisRevision, Evaluation
from records.dlp_completeness import classify_cycle, cycle_states
from records.models import Blob, Content, Message
from records.processing_status import describe


class CycleStateTests(SimpleTestCase):
    def test_group_job_and_policy_states_do_not_mean_clean(self):
        meta = {"analysis__grouped_detection_pending": True}
        for status, expected in (("PENDING", "PENDING"), ("RUNNING", "PROCESSING"), ("DEAD", "PARTIAL"),
                                 ("CANCELLED", "PARTIAL"), ("DONE", "PARTIAL")):
            with self.subTest(status=status):
                stage = {"kind": "neural.grouped", "status": status}
                self.assertEqual(classify_cycle("ANALYZED", meta, [stage], None, None)["state"], expected)
        self.assertEqual(classify_cycle("ANALYZED", {}, [], None, None)["state"], "UNKNOWN")
        self.assertEqual(classify_cycle("ANALYZED", {}, [], {"status":"DEAD"}, None)["policy_state"], "error")

    def test_saved_assessment_must_be_complete(self):
        policy = {"pk": "p", "status": "DONE"}
        for incomplete, state in ((True, "PARTIAL"), (False, "ANALYZED"), (None, "UNKNOWN")):
            result = classify_cycle("ANALYZED", {}, [], policy,
                                    {"job_id":"p", "decisions_present":True, "incomplete":incomplete})
            self.assertEqual(result["state"], state)

    def test_current_detector_work_not_previous_evidence(self):
        from types import SimpleNamespace
        cycle = classify_cycle("ANALYZED", {}, [{"kind":"neural.grouped","status":"RUNNING"}], None, None)
        result = describe(SimpleNamespace(status="ANALYZED", content_id="current"), cycle=cycle)
        self.assertEqual(result["state"], "PROCESSING")
        self.assertFalse(result["previous_evidence"])

    def test_quality_limit_is_presentation_only_and_requires_saved_policy(self):
        from copy import deepcopy
        meta = {"analysis__core_analysis_status": "ANALYZED",
                "analysis__grouped_detection__ocr_quality": {"documents": 1, "accepted": 95, "skipped": 5},
                "analysis__grouped_detection__needs_review": True,
                "analysis__engine_errors": [{"engine": "grouped", "error": "incomplete_detection"}]}
        policy = {"pk": "p", "status": "DONE"}
        evaluation = {"job_id": "p", "decisions_present": True, "incomplete": True}
        result = classify_cycle("PARTIAL", meta, [], policy, evaluation)
        self.assertEqual((result["state"], result["label"]), ("PARTIAL", "Проверено с ограничениями"))
        self.assertIn("95 из 100", result["reason"])
        self.assertEqual(classify_cycle("PARTIAL", meta, [], policy, None)["label"], "Неполный анализ")
        for engine in ("visual", "ml", "ocr"):
            failed = deepcopy(meta)
            failed["analysis__engine_errors"].append({"engine": engine, "error": "RuntimeError"})
            self.assertEqual(classify_cycle("PARTIAL", failed, [], policy, evaluation)["label"], "Неполный анализ")
        self.assertEqual(classify_cycle("PARTIAL", meta, [{"kind": "visual.detect", "status": "DEAD"}],
                                        policy, evaluation)["label"], "Неполный анализ")
        self.assertEqual(classify_cycle("PARTIAL", meta, [{"kind": "visual.detect", "status": "RUNNING"}],
                                        policy, evaluation)["state"], "PROCESSING")
        self.assertEqual(classify_cycle("PARTIAL", meta, [], {"pk": "p", "status": "DEAD"},
                                        evaluation)["label"], "Ошибка оценки политик")
        meta["analysis__core_analysis_status"] = "PARTIAL"
        self.assertEqual(classify_cycle("PARTIAL", meta, [], policy, evaluation)["label"], "Неполный анализ")

    def test_scope_limit_and_semantic_status_kinds(self):
        from types import SimpleNamespace
        from django.template.loader import render_to_string
        from records.processing_status import status_kind
        meta = {"analysis__core_analysis_status": "ANALYZED",
                "analysis__grouped_detection__scope_limits": ["window_limit"],
                "analysis__engine_errors": [{"engine": "grouped", "error": "incomplete_detection"}]}
        policy = {"pk": "p", "status": "DONE"}
        evaluation = {"job_id": "p", "decisions_present": True, "incomplete": True}
        cycle = classify_cycle("PARTIAL", meta, [], policy, evaluation)
        result = describe(SimpleNamespace(status="PARTIAL", content_id="current"), cycle=cycle)
        self.assertEqual((result["state"], result["kind"]), ("PARTIAL", "limited"))
        self.assertIn("лимит проверяемых фрагментов", result["reason"])
        meta["analysis__grouped_detection__scope_limits"] = ["unknown"]
        self.assertEqual(classify_cycle("PARTIAL", meta, [], policy, evaluation)["label"], "Неполный анализ")
        for state, label, kind in (
            ("ANALYZED", "Обработано", "complete"),
            ("PARTIAL", "Проверено с ограничениями", "limited"),
            ("PARTIAL", "Требуется проверка", "review"),
            ("PARTIAL", "Неполный анализ", "partial"),
            ("FAILED", "Ошибка анализа", "failed"),
            ("PENDING", "Ожидает обработки", "waiting"),
            ("PROCESSING", "Обрабатывается", "running"),
            ("UNKNOWN", "Полнота не подтверждена", "unknown"),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(status_kind(state, label), kind)
                html = render_to_string("records/_message_status_badge.html",
                    {"status": {"state": state, "label": label, "kind": kind}, "live": True})
                self.assertIn(f'data-status-kind="{kind}"', html)
                self.assertIn(f'data-status-icon="{kind}"', html)
                self.assertIn("data-status-label", html)
                self.assertIn(label, html)


class CycleDatabaseTests(TestCase):
    def setUp(self):
        blob = Blob.objects.create(sha="a"*64, size=1, data=b"x")
        self.old = Content.objects.create(normalized_sha="b"*64, text="old", analysis={"analysis_generation":"old"})
        self.current = Content.objects.create(normalized_sha="c"*64, text="current",
            analysis={"analysis_generation":"new", "configuration_sha256":"cfg"})
        self.mail = Message.objects.create(original_sha_ref=blob, content=self.current, format="eml", status="ANALYZED")

    def job(self, kind, status, key, **payload):
        return WorkItem.objects.create(kind=kind, status=status, queue="analysis", deduplication_key=key,
                                       payload={"message_id":self.mail.pk, **payload})

    def state(self):
        return cycle_states([self.mail])[self.mail.pk]

    def test_old_generation_does_not_block_current_and_current_sibling_does(self):
        self.job("neural.grouped", "RUNNING", "old", content_id=self.old.pk)
        self.assertEqual(self.state()["state"], "UNKNOWN")
        sibling = Content.objects.create(normalized_sha="d"*64, text="current",
            analysis={"analysis_generation":"new", "configuration_sha256":"cfg"})
        self.job("neural.grouped", "RUNNING", "new", content_id=sibling.pk)
        self.assertEqual(self.state()["state"], "PROCESSING")

    def test_policy_zero_matches_is_not_missing_decision_and_later_failure_blocks_it(self):
        revision = AnalysisRevision.objects.create(message=self.mail, fingerprint="e"*64,
            detector_version="1", message_status="ANALYZED", results={"content_id":self.current.pk})
        policy = self.job("policy.evaluate", "DONE", "p", analysis_id=str(revision.pk))
        policy.output = {"evaluation_complete":True}
        policy.save(update_fields=["output"])
        Evaluation.objects.create(job=policy, analysis=revision, policy_revisions=[], policy_snapshot=[],
                                  decisions=[], settings_snapshot={"incident_assessment":{"incomplete":False}})
        self.assertEqual(self.state()["state"], "ANALYZED")
        failure = self.job("policy.evaluate", "DEAD", "p2", analysis_id=str(revision.pk))
        failure.created_at = timezone.now()+timedelta(seconds=1)
        failure.save(update_fields=["created_at"])
        self.assertEqual(self.state()["policy_state"], "error")
        self.assertEqual(self.state()["state"], "PARTIAL")

    def test_missing_content_never_means_complete(self):
        self.mail.content = None
        self.mail.save(update_fields=["content"])
        self.assertEqual(self.state()["state"], "UNKNOWN")

    def test_parallel_policy_work_cannot_be_hidden_by_newer_done_job(self):
        revision = AnalysisRevision.objects.create(message=self.mail, fingerprint="f"*64,
            detector_version="1", message_status="ANALYZED", results={"content_id":self.current.pk})
        self.job("policy.evaluate", "RUNNING", "parallel", analysis_id=str(revision.pk))
        self.job("policy.evaluate", "DONE", "later", analysis_id=str(revision.pk))
        self.assertEqual(self.state()["state"], "PROCESSING")

    def test_pending_checks_exclude_old_generations_trials_and_superseded_work(self):
        from records.dlp_completeness import pending_current_checks
        self.job("neural.grouped", "RUNNING", "previous", content_id=self.old.pk)
        self.job("neural.grouped", "RUNNING", "trial", content_id=self.current.pk, trial={})
        superseded = self.job("neural.grouped", "RUNNING", "superseded", content_id=self.current.pk)
        superseded.output = {"superseded": True}
        superseded.save(update_fields=["output"])
        self.assertFalse(pending_current_checks(self.mail))
        sibling = Content.objects.create(normalized_sha="d"*64, text="current",
            analysis={"analysis_generation":"new", "configuration_sha256":"cfg"})
        self.job("neural.grouped", "PENDING", "sibling", content_id=sibling.pk)
        self.assertTrue(pending_current_checks(self.mail))

    def test_page_status_uses_fixed_scalar_queries(self):
        from django.test.utils import CaptureQueriesContext
        from django.db import connection
        self.job("neural.grouped", "RUNNING", "page", content_id=self.current.pk)
        with CaptureQueriesContext(connection) as queries:
            cycle_states([self.mail])
        # Empty revision sets skip the evaluation query.
        self.assertEqual(len(queries), 3)
        for query in queries:
            sql = query["sql"]
            self.assertNotIn('"text"', sql)
            self.assertNotIn('"subject"', sql)
            self.assertNotIn('"payload",', sql)
            self.assertNotIn('"artifact"', sql)

    def test_policy_completeness_uses_only_current_generation(self):
        from records.models import MailEvent
        from pipeline.services import claim
        from policy_engine.service import request_evaluation, evaluate
        MailEvent.objects.create(message=self.mail, source="test", source_key="generation-policy")
        self.current.analysis["findings"] = []
        self.current.save(update_fields=["analysis"])
        self.job("neural.grouped", "RUNNING", "old-policy-dependency", content_id=self.old.pk)
        policy = request_evaluation(self.mail.pk, "current-generation")
        evaluate(claim(policy.pk, "test"))
        self.assertFalse(Evaluation.objects.get(job=policy).settings_snapshot["incident_assessment"]["incomplete"])
        self.job("neural.grouped", "RUNNING", "current-policy-dependency", content_id=self.current.pk)
        policy = request_evaluation(self.mail.pk, "parallel-current")
        evaluate(claim(policy.pk, "test"))
        self.assertTrue(Evaluation.objects.get(job=policy).settings_snapshot["incident_assessment"]["incomplete"])

    def test_terminal_optional_inference_does_not_change_old_generation(self):
        from pipeline.services import sync_terminal_analysis
        old_job = self.job("neural.infer", "DEAD", "old-infer", content_id=self.old.pk)
        sync_terminal_analysis(old_job)
        self.mail.refresh_from_db()
        self.assertEqual(self.mail.status, "ANALYZED")
        current_job = self.job("neural.infer", "DEAD", "current-infer", content_id=self.current.pk)
        # Production caller holds a transaction; TestCase also does.
        sync_terminal_analysis(current_job)
        self.mail.refresh_from_db()
        self.assertEqual(self.mail.status, "PARTIAL")

    def test_missing_group_rule_uses_live_job_state_only_when_known(self):
        from records.analysis_presentation import detector_summary
        analysis = {"configuration_snapshot":{"groups":[
            {"category":{"id":"c", "mode":"custom", "combination":{"groups":[{"id":"g"}]}},
             "rules":[{"id":"r","kind":"ml","title":"2HEAD"}]}]}}
        for group_state, label in (("waiting","Ожидает проверки"), ("running","Проверяется"),
                                   ("error","Ошибка / отмена проверки"),
                                   ("unknown","Нет данных")):
            row = detector_summary(analysis, {"group_state":group_state})[0]
            self.assertEqual(list(row["statuses"]), [label])
            self.assertIsNone(row["max_score"])
