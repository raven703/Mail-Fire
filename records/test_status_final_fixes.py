"""Final targeted regressions; no database or inference services."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from app.check_diagnostics import execution_diagnostics
from records.analytics_dashboard import flow_counts, live_completed
from records.dlp_completeness import classify_cycle, status_message_groups


class FinalStatusFixTests(SimpleTestCase):
    @patch("records.workspace_options.options", return_value={"projection": False})
    def test_counters_classify_cohort_once(self, _options):
        rows = MagicMock()
        rows.only.return_value.iterator.return_value = iter([
            SimpleNamespace(pk="a", status="ANALYZED", content_id="c"),
            SimpleNamespace(pk="b", status="PARTIAL", content_id="d"),
        ])
        cycles = {"a": {"state": "ANALYZED", "label": "Обработано", "reason": ""},
                  "b": {"state": "FAILED", "label": "Ошибка анализа", "reason": ""}}
        with patch("records.dlp_completeness.cycle_states", return_value=cycles) as calculate, patch(
                "records.processing_status.latest_jobs", return_value={}):
            groups = status_message_groups(rows)
        self.assertEqual(groups["ANALYZED"], ["a"])
        self.assertEqual(groups["FAILED"], ["b"])
        calculate.assert_called_once()
        rows.only.return_value.iterator.assert_called_once()
        with patch("records.dlp_completeness.status_message_groups", return_value=groups) as classify:
            flow_counts(rows)
        classify.assert_called_once_with(rows)

    def test_unexplained_incomplete_policy_is_not_success(self):
        meta = {"analysis__execution_diagnostics": execution_diagnostics({})}
        policy = {"pk": "p", "status": "DONE"}
        for incomplete, state in ((True, "UNKNOWN"), (None, "UNKNOWN"), (False, "ANALYZED")):
            with self.subTest(incomplete=incomplete):
                self.assertEqual(classify_cycle("ANALYZED", meta, [], policy,
                    {"job_id": "p", "decisions_present": True, "incomplete": incomplete})["state"], state)

    def test_output_budget_is_not_input_coverage(self):
        for code, state in (("finding_limit", "ANALYZED"), ("document_chunk_limit", "PARTIAL")):
            with self.subTest(code=code):
                diagnostics = execution_diagnostics({"engine_errors": [{"engine": "semantic", "error": code}]})
                self.assertEqual(classify_cycle("PARTIAL", {"analysis__execution_diagnostics": diagnostics}, [],
                    {"pk": "p", "status": "DONE"},
                    {"job_id": "p", "decisions_present": True, "incomplete": False})["state"], state)

    def test_semantic_output_cap_after_full_scan(self):
        from pipeline.semantic_detection import compare_documents
        references = MagicMock()
        references.objects.filter.return_value.exclude.return_value.exclude.return_value.values_list.return_value = [("r1", "One"), ("r2", "Two")]
        chunks = MagicMock()
        index = chunks.objects.filter.return_value
        index.values_list.return_value.distinct.return_value = ["r1", "r2"]
        matches = index.annotate.return_value.filter.return_value.order_by.return_value.values.return_value
        matches.__getitem__.side_effect = [[{"source_id": key, "distance": .1, "chunk_index": 0, "text": "ref"}]
                                           for key in ("r1", "r2")]
        with patch("pipeline.semantic_detection.Reference", references), patch(
                "pipeline.semantic_detection.SemanticChunk", chunks), patch(
                "pipeline.semantic_detection.MAX_MATCHES", 1), patch(
                "pipeline.semantic_detection.prepare", side_effect=lambda text: text), patch(
                "records.semantic.chunks", return_value=["first", "second"]), patch(
                "records.semantic.vectors", return_value=[[0.], [1.]]):
            hits, errors, state = compare_documents([("body", "", "text")], ["r1", "r2"], .8)
        self.assertEqual(matches.__getitem__.call_count, 2)
        self.assertEqual(len(hits), 1)
        self.assertEqual(errors, [{"engine": "semantic", "error": "finding_limit"}])
        self.assertEqual(state, "OK")

    def test_legacy_completed_sql_uses_saved_assessment(self):
        # Execute the actual CASE from the production query with SQLite's JSON
        # operators; it needs neither PostgreSQL nor application data.
        import json
        import sqlite3
        now = datetime(2026, 12, 17, 12)
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        with patch("records.analytics_dashboard.connection") as connection:
            connection.cursor.return_value.__enter__.return_value = cursor
            live_completed(now, now, now)
        sql = cursor.execute.call_args.args[0]
        condition = sql.split("CASE\n", 1)[1].split("OR jsonb_typeof", 1)[0].strip()
        condition = condition.removeprefix("WHEN ")
        condition = condition.replace("e.settings_snapshot", "snapshot").replace("ar.message_status", "status")
        condition = condition.replace("#>> '{incident_assessment,incomplete}'", "->> '$.incident_assessment.incomplete'")
        db = sqlite3.connect(":memory:")
        try:
            for snapshot, status, incomplete in [
                ({"incident_assessment": {"incomplete": "false"}}, "ANALYZED", 0),
                ({"incident_assessment": {"incomplete": "true"}}, "ANALYZED", 1),
                ({"incident_assessment": {"incomplete": "false"}}, "PARTIAL", 1),
                ({"dlp_status": "FAILED", "incident_assessment": {"incomplete": "false"}}, "ANALYZED", 1),
            ]:
                with self.subTest(snapshot=snapshot, status=status):
                    actual = db.execute("SELECT " + condition + " FROM (SELECT ? AS snapshot, ? AS status)",
                                        [json.dumps(snapshot), status]).fetchone()[0]
                    self.assertEqual(actual, incomplete)
        finally:
            db.close()