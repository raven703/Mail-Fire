from unittest.mock import MagicMock, patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings

from pipeline.monitoring import service_snapshot, stage_snapshot


class MonitoringPanelTests(SimpleTestCase):
    @override_settings(MICE_PARSER_URL="http://parser", MICE_OCR_PARSER_URL="", MICE_CONVERTER_URL="http://converter")
    def test_fixed_services_and_unconfigured_state(self):
        with patch("pipeline.monitoring.httpx.Client") as client:
            client.return_value.__enter__.return_value.get.return_value.status_code = 200
            rows = service_snapshot()
        self.assertEqual([row["state"] for row in rows], ["available", "not configured", "available"])
        self.assertEqual(rows[-1]["name"], "Converter")

    def test_stage_percentiles_and_rendering(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = [("parse", "DONE", 3, 2, 4.5, 7.2, None, 0)]
        with patch("pipeline.monitoring.connection") as connect:
            connect.cursor.return_value.__enter__.return_value = cursor
            rows = stage_snapshot()
        self.assertEqual(rows[0]["p95_seconds"], 7.2)
        self.assertIn("percentile_cont(.95)", cursor.execute.call_args.args[0])
        html = render_to_string("pipeline/_stages.html", {"stages": rows})
        self.assertIn("parse", html)
        self.assertIn("p95", html)

    def test_workspace_templates_compile(self):
        from django.template.loader import get_template

        for name in ("identity/base.html", "pipeline/operations.html", "records/messages.html",
                     "records/incidents.html", "records/_selection_filters.html", "records/_investigation_filters.html"):
            with self.subTest(template=name):
                get_template(name)

    def test_stage_labels_and_maintenance_separation(self):
        from pipeline.job_display import stage_groups
        rows = [
            {"kind": "analysis.analyze", "status": "DONE", "count": 59},
            {"kind": "maintenance.resources", "status": "DONE", "count": 6397},
            {"kind": "maintenance.recover", "status": "DEAD", "count": 1},
            {"kind": "legacy.unknown", "status": "PENDING", "count": 2},
        ]
        main, maintenance = stage_groups(rows)
        self.assertEqual(main[0]["kind_label"], "Единый анализ письма")
        self.assertEqual(main[0]["status_label"], "Завершено")
        self.assertEqual(main[1]["kind_label"], "legacy.unknown")
        self.assertEqual([row["count"] for row in maintenance], [6397, 1])
        self.assertEqual(maintenance[1]["status_label"], "Ошибка")
        self.assertNotIn("kind_label", rows[0])


class JobFilterTests(TestCase):
    def setUp(self):
        from identity.models import User
        from pipeline.models import WorkItem

        self.user = User.objects.create_user("jobs-admin", role="admin", originals=True)
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        self.mail = WorkItem.objects.create(kind="analysis.analyze", queue="analysis",
            deduplication_key="test-mail", status="DONE")
        self.done = WorkItem.objects.create(kind="maintenance.resources", queue="maintenance",
            deduplication_key="test-maintenance-done", status="DONE")
        self.dead = WorkItem.objects.create(kind="maintenance.recover", queue="maintenance",
            deduplication_key="test-maintenance-dead", status="DEAD")
        self.running = WorkItem.objects.create(kind="neural.infer", queue="neural",
            deduplication_key="test-neural-running", status="RUNNING")
        self.url = "/operations/"

    def test_default_keeps_errors_and_hides_only_completed_maintenance(self):
        response = self.client.get(self.url, {"tab": "jobs"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({job.pk for job in response.context["jobs"]},
                         {self.mail.pk, self.dead.pk, self.running.pk})
        self.assertContains(response, 'name="status"')
        self.assertContains(response, 'name="kind"')
        self.assertContains(response, "Единый анализ письма")
        self.assertNotContains(response, "Повторить все доступные задания DEAD")

    def test_filters_and_stage_drilldown(self):
        for filters, expected in (
            ({"status": "DONE", "scope": "all"}, {self.mail.pk, self.done.pk}),
            ({"status": "active"}, {self.running.pk}),
            ({"scope": "maintenance"}, {self.done.pk, self.dead.pk}),
            ({"kind": "maintenance.resources", "status": "DONE"}, {self.done.pk}),
            ({"queue": "neural", "status": "RUNNING"}, {self.running.pk}),
            ({"status": "DEAD"}, {self.dead.pk}),
        ):
            with self.subTest(filters=filters):
                response = self.client.get(self.url, {"tab": "jobs", **filters})
                self.assertEqual({job.pk for job in response.context["jobs"]}, expected)
        self.assertContains(response, "Повторить все доступные задания DEAD")
        self.assertContains(response, "во всей системе")

    def test_control_return_only_accepts_local_filter_values(self):
        from urllib.parse import parse_qs, urlsplit
        from django.test import RequestFactory
        from pipeline.views import jobs_return_url

        request = RequestFactory().post("/", {"filter_status": "DEAD",
            "filter_queue": "neural", "filter_kind": "neural.infer",
            "filter_scope": "all", "return": "https://example.invalid/"})
        target = urlsplit(jobs_return_url(request))
        self.assertEqual(target.path, "/operations/")
        self.assertEqual(target.netloc, "")
        self.assertEqual(parse_qs(target.query)["queue"], ["neural"])
