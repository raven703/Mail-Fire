from datetime import timedelta
import os
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connection
from django.http import QueryDict
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from identity.models import User
from records.models import Blob, Category, Incident, MailEvent, Message
from records.analytics_dashboard import cohort, direction_rows, flow_counts, snapshot, statistics
from records.ui_filters import column_sort

class AnalyticsDashboardTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = User.objects.create_superuser("dashboard-admin", "test-password-long")
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()

    def mail(self, key, status="ANALYZED", risk=None, direction="INBOUND"):
        blob = Blob.objects.create(sha=("%064x" % key), data=b"mail", size=4)
        mail = Message.objects.create(original_sha_ref=blob, format="eml", status=status,
                                      subject="SECRET ORIGINAL", created_at=self.now-timedelta(minutes=1))
        event = MailEvent.objects.create(message=mail, source="test", source_key=str(key), direction=direction)
        if risk is not None:
            Incident.objects.create(message=mail, event=event, risk=risk, findings=[], policy_hits=[],
                                    created_at=mail.created_at)
        return mail

    def test_preview_scope_and_removal(self):
        from records.analytics_cache import aggregate, cache_key, write
        import time

        mail = self.mail(1, risk=80)
        def key(period="24"):
            return cache_key("summary", period, self.user)

        with self.settings(MICE_WORKSPACE_REDIS_URL=""):
            initial = key()
            entry = {"data": {"total": 1}, "updated": time.time() - 120}
            write(initial.rsplit(":", 1)[0], entry)
            with connection.cursor() as cursor:
                cursor.execute("SELECT mice_workspace_bump('messages')")
            self.assertNotEqual(initial, key())
            self.assertEqual(aggregate(key(), 15, dict), (entry, True))
            self.assertEqual(aggregate(key("168"), 15, dict), (None, True))
            self.user.access_version += 1
            self.assertEqual(aggregate(key(), 15, dict), (None, True))
            self.user.access_version -= 1
            Incident.objects.filter(message=mail).delete()
            self.assertEqual(aggregate(key(), 15, dict), (None, True))

    def test_tab_scopes_and_loading_fragment(self):
        self.mail(1, risk=80)
        start = self.now - timedelta(days=1)
        full = statistics(start, self.now, True)
        for tab in ("summary", "investigations", "violations", "reports", "export"):
            with patch("records.analytics_dashboard.flow_counts", wraps=flow_counts) as count:
                data = statistics(start, self.now, True, tab=tab)
            self.assertEqual(count.call_count, int(tab in ("summary", "reports", "export")))
            self.assertEqual(data, {k: full[k] for k in data})
            self.assertEqual("domains" in data, tab == "violations")
            self.assertEqual("analysts" in data, tab == "investigations")
        with patch("records.analytics_dashboard.statistics") as calculate:
            with self.captureOnCommitCallbacks() as callbacks:
                response = self.client.get("/analytics/?tab=summary&aggregates=1", HTTP_HX_REQUEST="true")
            self.assertContains(response, "Обновление статистики")
            self.assertNotContains(response, "mice-analytics-data")
            self.assertNotContains(response, "mice-content")
            self.assertTrue(callbacks)
            calculate.assert_not_called()

    def test_cache_dependencies_and_projection_after_reanalysis(self):
        from policy_engine.models import AnalysisRevision
        from records.analytics_cache import cache_key
        from records.models import Audit, MessageSummary
        from records.workspace_summary import SUMMARY_VERSION

        mail = self.mail(1, risk=80)
        def key(period="24"):
            return cache_key("summary", period, self.user)

        initial = key()
        self.assertNotEqual(initial, key("168"))
        self.user.role = "observer"
        self.assertNotEqual(initial, key())
        self.user.role = "admin"
        Incident.objects.filter(message=mail).update(status="CLOSED")
        changed = key()
        self.assertNotEqual(initial, changed)
        Audit.objects.create(action="incident_decision", target=mail.pk, actor=self.user.pk,
                             details={"status": "CLOSED", "before": {"status": "OPEN"}})
        decision = key()
        self.assertNotEqual(changed, decision)
        rows = cohort(self.now - timedelta(days=1), self.now)
        MessageSummary.objects.filter(message_id=mail.pk).update(
            valid=True, version=SUMMARY_VERSION, state="ANALYZED")
        with patch("records.dlp_completeness.cycle_states") as classify:
            self.assertEqual(flow_counts(rows)["analyzed"], 1)
            classify.assert_not_called()
        AnalysisRevision.objects.create(message=mail, fingerprint="updated", detector_version="test",
                                        message_status="PARTIAL", results={})
        self.assertNotEqual(decision, key())
        with patch("records.dlp_completeness.cycle_states", return_value={
                mail.pk: {"state": "PARTIAL", "label": "Частично", "reason": ""}}) as classify:
            self.assertEqual(flow_counts(rows)["incomplete"], 1)
            classify.assert_called_once()

    def test_flow_with_only_one_status_group(self):
        message = self.mail(99, status="PENDING", risk=80)
        rows = cohort(self.now-timedelta(days=1), self.now)
        for status, counter in (("PENDING", "pending"), ("FAILED", "incomplete")):
            with self.subTest(status=status):
                Message.objects.filter(pk=message.pk).update(status=status)
                counts = flow_counts(rows)
                self.assertEqual(counts["total"], 1)
                self.assertEqual(counts[counter], 1)
                self.assertEqual(counts["with_incident"], 1)
                self.assertEqual(counts["no_incident"], 0)
                self.assertEqual(counts["high"], 0)

    def test_flow_is_disjoint_and_delivery_not_double_counted(self):
        one = self.mail(1, risk=80)
        MailEvent.objects.create(message=one, source="test", source_key="duplicate", direction="OUTBOUND")
        self.mail(2, direction="INTERNAL")
        self.mail(3, status="FAILED", risk=75)
        self.mail(4, status="PENDING")
        rows=cohort(self.now-timedelta(days=1), self.now)
        # This fixture has no persisted DLP cycle. Supply its completed states
        # explicitly rather than treating missing assessments as successful.
        completed = {pk: {"state": "ANALYZED", "label": "Обработано", "reason": ""}
                     for pk in rows.filter(status="ANALYZED").values_list("pk", flat=True)}
        with patch("records.dlp_completeness.cycle_states", return_value=completed):
            f = flow_counts(rows)
        self.assertEqual((f["total"],f["analyzed"],f["high"],f["no_incident"],f["incomplete"],f["pending"]),(4,2,1,1,1,1))
        self.assertEqual(sum(r["count"] for r in direction_rows(rows)),4)

    def test_live_and_overview_are_separate_and_live_is_redacted(self):
        self.mail(1, risk=90)
        response=self.client.get("/analytics/?live_data=1")
        self.assertEqual(response.status_code,200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(response,"SECRET ORIGINAL")
        self.assertContains(self.client.get("/analytics/?tab=live"),"data-live-screen")
        self.assertNotContains(self.client.get("/overview/"),"data-live-screen")
        self.assertEqual(self.client.get("/analytics/?export=summary").status_code,200)

    def test_historical_policy_hits_excluded(self):
        mail=self.mail(1,risk=80)
        Incident.objects.filter(message=mail).update(policy_hits=[
            {"active":True,"name":"current","findings":[{"category":"PHONE"}]},
            {"active":False,"name":"old","findings":[{"category":"OTHER"}]}])
        data=statistics(self.now-timedelta(days=1),self.now)
        self.assertEqual(data["policies"],[{"name":"current","count":1}])
        self.assertEqual([r["id"] for r in data["categories"]],["PHONE"])

    def test_snapshot_utc_event_identity_and_bounded_queries(self):
        for key in range(1, 21):
            self.mail(key, risk=80)
        with CaptureQueriesContext(connection) as queries:
            data = snapshot(self.now)
        # The unified dashboard also reads the current DLP cycle and latest
        # analysis jobs for the cohort and the event feed (batched, no N+1).
        self.assertLessEqual(len(queries), 19)
        for key in range(21, 41):
            self.mail(key, risk=80)
        with CaptureQueriesContext(connection) as more_queries:
            snapshot(self.now)
        self.assertEqual(len(queries), len(more_queries))
        self.assertLessEqual(len(data["traffic"]), 61)
        self.assertLessEqual(len(data["events"]), 12)
        self.assertEqual(len({event["id"] for event in data["events"]}), len(data["events"]))
        self.assertTrue(data["updated"].endswith("+00:00"))
        self.assertTrue(all(row["t"].endswith("+00:00") for row in data["traffic"]))
        for query in queries:
            sql = query["sql"].lstrip().upper()
            self.assertTrue(sql.startswith("SELECT") or
                            (sql.startswith("DECLARE ") and "CURSOR " in sql and "FOR SELECT " in sql))
            for field in ('"subject"', '"body"', '"results"', '"risk_findings"',
                          '"policy_snapshot"', '"original_sha"'):
                # Allow the scalar cycle identifier, never the full revision.
                self.assertNotIn(field, query["sql"].replace("\"results\" ->> 'content_id'", ""))

    def test_live_rates_queue_and_saved_results_are_real(self):
        from pipeline.models import WorkItem
        from policy_engine.models import AnalysisRevision, Evaluation

        now = self.now
        current = self.mail(101, risk=80)
        older = self.mail(102, status="PENDING")
        waiting = self.mail(103, status="PENDING")
        Message.objects.filter(pk=current.pk).update(created_at=now-timedelta(seconds=15))
        Message.objects.filter(pk__in=(older.pk, waiting.pk)).update(created_at=now-timedelta(days=1))
        MailEvent.objects.filter(message=current).update(created_at=now-timedelta(seconds=15), source="smtp")
        MailEvent.objects.create(message=current, source="smtp", source_key="second-smtp", direction="INBOUND",
                                 created_at=now-timedelta(seconds=5))
        for index, (mail, kind, status) in enumerate((
            (older, "analysis.analyze", "RUNNING"), (older, "ocr.complete", "PENDING"),
            (waiting, "ingestion.parse", "PENDING"), (waiting, "extraction.extract", "PENDING"),
            (current, "notifications.deliver", "PENDING"),
        )):
            WorkItem.objects.create(kind=kind, queue="analysis", status=status,
                                    deduplication_key=f"test-active:{index}", payload={"message_id": mail.pk})
        revision = AnalysisRevision.objects.create(message=current, fingerprint="a"*64,
            detector_version="test", message_status="ANALYZED", results={})
        for i, trigger in enumerate(("analysis", "grouped", "delivery")):
            job = WorkItem.objects.create(kind="policy.evaluate", queue="policy", status="DONE",
                deduplication_key=f"policy:{current.pk}:{trigger}:{i}", payload={"message_id": current.pk},
                finished_at=now-timedelta(seconds=5-i),
                output={"evaluation_complete": True, "matches": 1})
            Evaluation.objects.create(job=job, analysis=revision, policy_revisions=[], policy_snapshot=[],
                settings_snapshot={"incident_assessment":{"risk": 80, "incomplete": False, "previous_risk": None}})
        data = snapshot(now)
        activity = data["activity"]
        self.assertEqual(activity["received"], 1)
        self.assertEqual(activity["directions"]["INBOUND"], 1)
        self.assertEqual(activity["smtp_receipts"], 2)
        self.assertEqual(activity["queue"], {"queued": 1, "running": 1})
        self.assertEqual(activity["completed"], 1)
        self.assertEqual(activity["outcomes"]["high"], 1)
        self.assertGreaterEqual(sum(row["count"] for row in activity["completion_series"]), 1)
        self.assertEqual(snapshot(now+timedelta(seconds=61))["activity"]["received"], 0)
        self.assertEqual(snapshot(now+timedelta(seconds=61))["activity"]["completed"], 0)

    def test_live_saved_outcomes_windows_and_excluded_reevaluations(self):
        from pipeline.models import WorkItem
        from policy_engine.models import AnalysisRevision, Evaluation
        from records.analytics_dashboard import live_completed, utc_stamp

        now = self.now.replace(hour=0, minute=0, second=30, microsecond=0)
        revisions = {}
        sequence = 0

        def result(key, seconds, *, trigger="analysis", status="DONE", complete=True,
                   saved=True, message_status="ANALYZED", risk=0, incomplete=False,
                   matches=0, previous=None):
            nonlocal sequence
            if key not in revisions:
                mail = self.mail(key)
                revisions[key] = AnalysisRevision.objects.create(message=mail, fingerprint=f"{key:064x}",
                    detector_version="test", message_status=message_status, results={"private": "NOT READ"})
            revision = revisions[key]
            sequence += 1
            job = WorkItem.objects.create(kind="policy.evaluate", queue="policy", status=status,
                deduplication_key=f"policy:{revision.message_id}:{trigger}:{sequence}",
                payload={"message_id": revision.message_id}, finished_at=now-timedelta(seconds=seconds),
                output={"evaluation_complete": complete, "matches": matches})
            if saved:
                Evaluation.objects.create(job=job, analysis=revision, policy_revisions=[], policy_snapshot=[],
                    settings_snapshot={"incident_assessment": {
                        "risk": risk, "incomplete": incomplete, "previous_risk": previous}})

        result(201, 40, risk=90)  # Previous calendar minute, still in rolling window.
        result(201, 10, trigger="inference")  # Latest rolling result wins: clean.
        result(201, 5, trigger="grouped", risk=90, complete=False)  # Superseded/non-result.
        result(202, 9, trigger="semantic", risk=20, matches=1)
        result(203, 8, trigger="grouped", risk=50)
        result(204, 7, trigger="inference", risk=90)
        result(205, 6, message_status="PARTIAL", risk=90)
        result(206, 6, incomplete=True)
        result(207, 6, risk="legacy malformed risk")
        result(208, 6, previous=30)  # Saved zero with previous incident is LOW, not clean.
        result(209, 60)  # Inclusive lower bound.
        result(210, 61)  # Historical graph only.
        for i, trigger in enumerate(("delivery", "batch", "before-inference", "before-semantic")):
            result(220+i, 4, trigger=trigger, risk=90)
        result(225, 4, saved=False)
        result(226, 4, status="CANCELLED")
        result(227, 0)  # Exclusive upper bound.
        rates, series = live_completed(now, now-timedelta(minutes=60), now-timedelta(seconds=60))
        self.assertEqual(rates, {"clean": 2, "low": 2, "medium": 1, "high": 1, "pending": 3})
        self.assertEqual(series, [
            {"t": utc_stamp(now.replace(minute=0, second=0)-timedelta(minutes=1)), "count": 3},
            {"t": utc_stamp(now.replace(second=0)), "count": 8},
        ])

    def test_live_receipts_midnight_boundaries_and_orphan_jobs(self):
        from pipeline.models import WorkItem

        now = self.now.replace(hour=0, minute=0, second=30, microsecond=0)
        for key, seconds, direction in ((301, 60, "OUTBOUND"), (302, 59, "INTERNAL"),
                                        (303, 1, None), (304, 61, "INBOUND"), (305, 0, "INBOUND")):
            mail = self.mail(key)
            Message.objects.filter(pk=mail.pk).update(created_at=now-timedelta(seconds=seconds))
            if direction is None:
                MailEvent.objects.filter(message=mail).delete()
            else:
                MailEvent.objects.filter(message=mail).update(direction=direction, source="smtp",
                                                             created_at=now-timedelta(seconds=seconds))
        for key, payload in (("orphan", {"message_id": "missing"}), ("null", {"message_id": None}),
                             ("absent", {})):
            WorkItem.objects.create(kind="analysis.analyze", queue="analysis", status="RUNNING",
                                    deduplication_key=key, payload=payload)
        data = snapshot(now)
        self.assertEqual(data["flow"]["total"], 1)
        self.assertEqual(data["activity"]["received"], 3)
        self.assertEqual(data["activity"]["directions"],
                         {"INBOUND": 0, "OUTBOUND": 1, "INTERNAL": 1, "UNKNOWN": 1})
        self.assertEqual(data["activity"]["smtp_receipts"], 2)
        self.assertEqual(data["activity"]["queue"], {"queued": 0, "running": 0})

    def test_permissions_for_pages_polling_and_exports(self):
        paths = ("/analytics/", "/analytics/?live_data=1", "/analytics/?export=summary",
                 "/analytics/?export=timeline")
        self.client.logout()
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 302)
        self.user.role = "disabled"
        self.user.save()
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 403)

    def test_all_tabs_htmx_exports_and_observer_redaction(self):
        self.mail(1, risk=90)
        self.user.role, self.user.originals = "observer", False
        self.user.save()
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        for tab in ("summary", "live", "violations", "investigations", "reports"):
            response = self.client.get("/analytics/", {"tab": tab}, HTTP_HX_REQUEST="true")
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "SECRET ORIGINAL")
            self.assertNotContains(response, "Домены отправителей")
            self.assertContains(response, 'data-tab="' + tab + '"')
        self.assertEqual(self.client.post("/analytics/?live_data=1").status_code, 405)

    def test_empty_snapshot_and_midnight_are_real_not_simulated(self):
        now = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        data = snapshot(now)
        self.assertEqual(data["flow"]["total"], 0)
        self.assertEqual(data["traffic"], [])
        self.assertEqual(data["events"], [])
        self.assertEqual(data['activity']['received'], 0)
        self.assertEqual(data['activity']['completed'], 0)

    def test_categories_distinct_legacy_and_filters_agree(self):
        Category.objects.update_or_create(pk="RU_PHONE", defaults={"name": "PR110 телефон", "active": True})
        mail = self.mail(1, risk=80)
        Incident.objects.filter(message=mail).update(policy_hits=[
            {"active": True, "name": "current", "findings": [{"category": "RU_PHONE"}]},
            {"active": True, "name": "current", "findings": [{"category": "RU_PHONE"}]},
            {"active": False, "name": "old", "findings": [{"category": "OTHER"}]},
        ])
        other = self.mail(2, risk=30)
        Incident.objects.filter(message=other).update(findings=[{"category": "RU_PHONE"}])
        data = statistics(self.now-timedelta(days=1), self.now)
        row = next(row for row in data["categories"] if row["id"] == "RU_PHONE")
        self.assertEqual((row["count"], row["messages"]), (2, 2))
        response = self.client.get("/incidents/?status=&category=RU_PHONE")
        self.assertEqual(response.context["page"].paginator.count, 2)
        self.assertIn("RU_PHONE", [c.pk for c in response.context["categories"]])

    def test_column_sort_preserves_multiselect_and_resets_pagination(self):
        values = QueryDict("category=A&category=B&sort=risk&order=desc&page=3&thread_page=2&status=NEW")
        result = column_sort(values, "risk")
        query = QueryDict(result["query"])
        self.assertEqual(query.getlist("category"), ["A", "B"])
        self.assertEqual(query["order"], "asc")
        self.assertNotIn("page", query)
        self.assertNotIn("thread_page", query)

    def test_risk_subject_sort_and_direction_positions(self):
        self.user.originals = True
        self.user.save()
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()
        first = self.mail(1, risk=80)
        second = self.mail(2, risk=20)
        Message.objects.filter(pk=first.pk).update(subject="Z subject")
        Message.objects.filter(pk=second.pk).update(subject="A subject")
        for path, attribute in (("messages", "pk"), ("incidents", "message_id")):
            response = self.client.get(f"/{path}/?status=&sort=risk&order=asc")
            self.assertEqual([getattr(row, attribute) for row in response.context["page"]], [second.pk, first.pk])
            self.assertNotContains(response, "Источник / направление")
            self.assertContains(response, 'class="mail-direction mail-direction-in"')
            response = self.client.get(f"/{path}/?status=&sort=subject&order=asc")
            self.assertEqual([getattr(row, attribute) for row in response.context["page"]], [second.pk, first.pk])

    def test_exact_policy_drilldown_and_malformed_legacy_json(self):
        for key, name in ((1, "Policy"), (2, "Policy extended")):
            mail = self.mail(key, risk=80)
            Incident.objects.filter(message=mail).update(policy_hits=[{"active": True, "name": name}])
        malformed = self.mail(3, risk=20)
        Incident.objects.filter(message=malformed).update(policy_hits={})
        response = self.client.get("/incidents/?status=&policy=Policy&policy_exact=1")
        self.assertEqual(response.context["page"].paginator.count, 1)


def fixture_live_count(data, count):
    """Only browser fixtures: set cumulative and recent activity independently."""
    data["flow"].update(total=count, analyzed=count, no_incident=count)
    data["directions"][0]["count"] = count
    data["activity"]["directions"]["INBOUND"] = count
    data["activity"]["outcomes"]["clean"] = count
    data["activity"].update(received=count, completed=count)


@skipUnless(os.environ.get("MICE_DASHBOARD_BROWSER_TEST") == "1", "targeted browser opt-in")
class AnalyticsDashboardBrowserTests(StaticLiveServerTestCase):
    def test_continuous_flow_lifecycle(self):
        from playwright.sync_api import sync_playwright, expect

        User.objects.create_superuser("pr112-browser", "pr112-browser-password", originals=True)
        data = snapshot(timezone.now())
        fixture_live_count(data, 10)
        with patch("records.analytics_dashboard.snapshot", side_effect=lambda now: data), sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("MICE_CHROMIUM_PATH"))
            page = browser.new_page(viewport={"width": 1440, "height": 1000}, reduced_motion="reduce")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script("""(() => {
              const request=window.requestAnimationFrame.bind(window),cancel=window.cancelAnimationFrame.bind(window);
              const pending=new Set();window.flowFrames={pending,calls:0,max:0};
              window.requestAnimationFrame=callback=>{
                const tracked=callback.name==='tick';
                const id=request(time=>{pending.delete(id);if(tracked)window.flowFrames.calls++;callback(time);});
                if(tracked){pending.add(id);window.flowFrames.max=Math.max(window.flowFrames.max,pending.size);}return id;
              };
              window.cancelAnimationFrame=id=>{pending.delete(id);cancel(id);};
            })();""")
            page.goto(self.live_server_url)
            page.locator('[name="username"]').fill("pr112-browser")
            page.locator('[name="password"]').fill("pr112-browser-password")
            page.get_by_role("button", name="Войти", exact=True).click()
            page.wait_for_url("**/overview/")
            page.locator('#workspace-navigation a[href^="/analytics/"]').click()
            page.locator(".analytics-tabs").get_by_role("link", name="Мониторинг Live", exact=True).click()
            host = page.locator('[data-chart="flow"]')
            expect(host.locator("svg")).to_be_visible()
            expect(page.locator('[data-chart="live-kpis"] .analytics-kpi')).to_have_count(6)
            expect(page.locator('[data-chart="live-kpis"]')).to_contain_text("SMTP: 0 доставок/мин")
            expect(page.locator('[data-chart="live-timeline"]')).to_contain_text("Обработано (оценки)")
            expect(host.locator('[data-flow-channel="INBOUND"] [data-flow-rate]')).to_have_text("10 /мин")
            page.evaluate("""() => {
              window.flowSVG=document.querySelector('[data-chart=flow] svg');
              window.flowDots=[...flowSVG.querySelectorAll('[data-flow-particle]')];
              window.firstDot=flowDots[0];
            }""")
            assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
            for key in ("INBOUND", "out-clean"):
                dot = host.locator(f'[data-flow-channel="{key}"] circle').first
                expect(dot).to_be_visible()
                before = float(dot.get_attribute("cx"))
                page.wait_for_timeout(200)
                assert float(dot.get_attribute("cx")) > before, key
            fixture_live_count(data, 10000)
            with page.expect_response(lambda response: "live_data=1" in response.url):
                pass
            line = host.locator('[data-flow-channel="INBOUND"] [data-flow-line]')
            page.wait_for_timeout(250)
            intermediate = float(line.get_attribute("stroke-width"))
            assert 13 < intermediate < 36, intermediate
            page.wait_for_timeout(550)
            assert float(line.get_attribute("stroke-width")) == 36
            assert page.evaluate("document.querySelector('[data-chart=flow] svg')===flowSVG && flowDots.every((dot,i)=>dot===flowSVG.querySelectorAll('[data-flow-particle]')[i])")
            with page.expect_response(lambda response: "live_data=1" in response.url):
                pass
            before = page.evaluate("firstDot.getAttribute('cx')")
            page.wait_for_timeout(200)
            assert page.evaluate("firstDot.getAttribute('cx')") != before
            assert page.evaluate("firstDot===document.querySelector('[data-flow-particle]')")
            for theme in ("dark", "light"):
                page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
                expect(host.locator(".analytics-brand-"+theme)).to_be_visible()
                assert line.evaluate("el=>Number(getComputedStyle(el).opacity)") > .35
                assert host.locator("circle").first.evaluate("el=>getComputedStyle(el).fill !== getComputedStyle(el).stroke")
                output = Path(__file__).resolve().parents[1] / ".pytest_cache" / "pr112-browser"
                output.mkdir(exist_ok=True)
                page.screenshot(path=str(output / (theme+".png")), full_page=True)
            page.get_by_role("button", name="Полноэкранный режим", exact=True).click()
            page.wait_for_function("document.fullscreenElement !== null")
            assert page.evaluate("flowSVG===document.querySelector('[data-chart=flow] svg')")
            page.get_by_role("button", name="Выйти из полноэкранного режима", exact=True).click()
            page.wait_for_function("document.fullscreenElement === null")
            # Changing OS motion preferences must never interrupt the Live flow.
            for preference in ("no-preference", "reduce"):
                page.emulate_media(reduced_motion=preference)
                assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches") == (preference == "reduce")
                dot = host.locator('[data-flow-channel="INBOUND"] circle').first
                expect(dot).to_be_visible()
                calls = page.evaluate("flowFrames.calls")
                before = dot.get_attribute("cx"), dot.get_attribute("cy")
                page.wait_for_timeout(200)
                assert page.evaluate("flowFrames.calls") > calls
                assert (dot.get_attribute("cx"), dot.get_attribute("cy")) != before
                assert page.evaluate("flowFrames.pending.size") == 1
                assert page.evaluate("firstDot===document.querySelector('[data-flow-particle]')")
            # Exercise visibility handling without relying on headless tab activation.
            page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'))")
            calls = page.evaluate("flowFrames.calls")
            page.wait_for_timeout(200)
            assert page.evaluate("flowFrames.calls") == calls
            page.evaluate("delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))")
            fixture_live_count(data, 0)
            with page.expect_response(lambda response: "live_data=1" in response.url):
                pass
            page.wait_for_timeout(850)
            assert page.evaluate("flowFrames.pending.size") == 0
            assert host.locator('[data-flow-particle][visibility="visible"]').count() == 0
            assert float(line.get_attribute("stroke-width")) == 1
            fixture_live_count(data, 1)
            with page.expect_response(lambda response: "live_data=1" in response.url):
                pass
            page.wait_for_timeout(850)
            assert page.evaluate("flowFrames.pending.size") == 1
            assert host.locator('[data-flow-particle][visibility="visible"]').count() == 4
            # Cumulative volume is unchanged; silence the rolling rates only.
            data['activity']['directions']['INBOUND'] = 0
            data['activity']['outcomes']['clean'] = 0
            data['activity'].update(received=0, completed=0)
            with page.expect_response(lambda response: 'live_data=1' in response.url):
                pass
            page.wait_for_timeout(250)
            dot = host.locator('[data-flow-channel="INBOUND"] circle').first
            opacity = float(dot.evaluate("el=>getComputedStyle(el).opacity"))
            assert 0 < opacity < 1, opacity
            page.wait_for_timeout(600)
            assert page.evaluate('flowFrames.pending.size') == 0
            assert host.locator('[data-flow-particle][visibility="visible"]').count() == 0
            assert float(line.get_attribute('stroke-width')) > 1
            fixture_live_count(data, 1)
            with page.expect_response(lambda response: 'live_data=1' in response.url):
                pass
            page.wait_for_timeout(850)
            expect(dot).to_be_visible()
            before = dot.get_attribute("cx"), dot.get_attribute("cy")
            page.wait_for_timeout(200)
            assert (dot.get_attribute("cx"), dot.get_attribute("cy")) != before
            assert page.evaluate('flowFrames.pending.size') == 1
            for _ in range(3):
                page.locator(".analytics-tabs").get_by_role("link", name="Общая статистика", exact=True).click()
                expect(page.locator('[data-analytics-root]')).to_have_attribute("data-tab", "summary")
                page.wait_for_timeout(300)
                assert page.evaluate("flowFrames.pending.size") == 0
                calls = page.evaluate("flowFrames.calls")
                page.wait_for_timeout(150)
                assert page.evaluate("flowFrames.calls") == calls
                page.locator(".analytics-tabs").get_by_role("link", name="Мониторинг Live", exact=True).click()
                expect(page.locator('[data-flow-line]').first).to_be_visible()
                page.wait_for_timeout(300)
                assert page.evaluate("flowFrames.pending.size") == 1
            assert page.evaluate("flowFrames.max") == 1
            assert not errors, errors
            browser.close()

    def test_visual_polish_contract(self):
        from playwright.sync_api import sync_playwright, expect

        User.objects.create_superuser("pr111-browser", "pr111-browser-password", originals=True)
        data = snapshot(timezone.now())
        with patch("records.analytics_dashboard.snapshot", side_effect=lambda now: data), sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("MICE_CHROMIUM_PATH"))
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(self.live_server_url)
            page.locator('[name="username"]').fill("pr111-browser")
            page.locator('[name="password"]').fill("pr111-browser-password")
            page.get_by_role("button", name="Войти", exact=True).click()
            page.wait_for_url("**/overview/")
            for count in (0, 1, 10, 100, 500, 10000, 100000):
                # Deliberate rendering fixtures only; never simulate production events.
                fixture_live_count(data, count)
                page.goto(self.live_server_url + "/analytics/?tab=live")
                host = page.locator('[data-chart="flow"]')
                expect(host.locator("svg")).to_be_visible()
                expect(page.locator('[data-analytics-root]')).to_have_attribute("data-analytics-ready", "1")
                channels = host.locator('[data-flow-line]')
                assert channels.count() == 9
                widths = channels.evaluate_all("nodes=>nodes.map(n=>Number(n.getAttribute('stroke-width')))")
                assert max(widths) <= 36
                pulses = host.locator('[data-flow-particle][visibility="visible"]')
                import math
                expected = 0 if not count else 2 + math.floor(6 * min(1, math.log10(1+count)/math.log10(10001)))
                assert pulses.count() == expected * 2
                assert host.locator('[data-flow-particle]').count() == 72
                assert channels.first.get_attribute("d").startswith("M230 ")
                assert channels.nth(4).get_attribute("d").startswith("M493 182")
                assert "DLP-анализ" not in host.inner_text()
                assert host.locator("svg text").filter(has_text="MICE").count() == 0
                for theme in ("light", "dark", "light"):
                    page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
                    expect(host.locator(".analytics-brand-" + theme)).to_be_visible()
                    other = "dark" if theme == "light" else "light"
                    expect(host.locator(".analytics-brand-" + other)).not_to_be_visible()
                    href = host.locator(".analytics-brand-" + theme).get_attribute("href")
                    response = page.request.get(self.live_server_url + href)
                    assert response.status == 200 and response.headers["content-type"].startswith("image/")
                if count:
                    first = pulses.first
                    before = first.get_attribute("cx")
                    page.wait_for_timeout(200)
                    assert first.get_attribute("cx") != before
            page.emulate_media(reduced_motion="reduce")
            assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
            particle = page.locator('[data-flow-particle]').first
            for theme in ("light", "dark"):
                page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
                expect(particle).to_be_visible()
                before = particle.get_attribute("cx"), particle.get_attribute("cy")
                page.wait_for_timeout(200)
                assert (particle.get_attribute("cx"), particle.get_attribute("cy")) != before
            # Keep reduced motion enabled during the network failure/recovery test.
            page.route("**/*live_data=1", lambda route: route.abort())
            expect(page.locator("[data-live-screen]")).to_have_class("analytics-live analytics-stale", timeout=7000)
            particle = page.locator('[data-flow-particle]').first
            before = particle.get_attribute("cx")
            page.wait_for_timeout(200)
            assert particle.get_attribute("cx") == before
            page.unroute("**/*live_data=1")
            expect(page.locator("[data-live-screen]")).to_have_class("analytics-live", timeout=7000)
            before = particle.get_attribute("cx")
            page.wait_for_timeout(200)
            assert particle.get_attribute("cx") != before
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors, errors
            browser.close()

    def test_analyst_dashboard_acceptance(self):
        from playwright.sync_api import sync_playwright, expect

        User.objects.create_superuser("pr110-browser", "pr110-browser-password", originals=True)
        category = Category.objects.create(pk="pr110-browser", name="PR110 Телефон", mode="custom")
        for index in range(52):
            blob = Blob.objects.create(sha="%064x" % (index+1000), data=b"mail", size=4)
            mail = Message.objects.create(original_sha_ref=blob, format="eml", status="ANALYZED",
                                          subject="PRIVATE SUBJECT " + str(index), sender="secret@example.invalid")
            event = MailEvent.objects.create(message=mail, source="browser", source_key=str(index), direction="INBOUND")
            Incident.objects.create(message=mail, event=event, risk=(20, 50, 90)[index % 3], findings=[],
                                    policy_hits=[{"active": True, "name": "Browser policy", "findings": [{"category": category.pk}]}])
        output = Path(__file__).resolve().parents[1] / ".pytest_cache" / "pr110-browser"
        output.mkdir(exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("MICE_CHROMIUM_PATH"))
            page = browser.new_page(viewport={"width": 1440, "height": 1000}, timezone_id="America/New_York")
            errors, polls = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: polls.append(request.url) if "live_data=1" in request.url else None)
            page.add_init_script("window.dashboardSwaps=0;document.addEventListener('htmx:afterSwap',()=>window.dashboardSwaps++)")
            page.goto(self.live_server_url)
            page.locator('[name="username"]').fill("pr110-browser")
            page.locator('[name="password"]').fill("pr110-browser-password")
            page.get_by_role("button", name="Войти", exact=True).click()
            page.wait_for_url("**/overview/")
            for theme in ("light", "dark"):
                page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
                page.locator('#workspace-navigation a[href^="/analytics/"]').click()
                expect(page.locator('[data-chart="timeline"] svg')).to_be_visible()
                for tab, text in (("summary", "Общая статистика"), ("violations", "Нарушения"),
                                  ("investigations", "Расследования"), ("reports", "Отчёты"), ("live", "Мониторинг Live")):
                    page.locator(".analytics-tabs").get_by_role("link", name=text, exact=True).click()
                    expect(page.locator(f'[data-analytics-root][data-tab="{tab}"]')).to_be_visible()
                    expect(page.locator(f'[data-analytics-root][data-tab="{tab}"]')).to_have_attribute("data-analytics-ready", "1")
                    expect(page.locator(".analytics-chart svg").first).to_be_visible()
                    page.wait_for_timeout(250)
                    for plot in page.locator(".analytics-horizontal-plot").all():
                        geometry = plot.evaluate("el=>({height:el.getBoundingClientRect().height,css:getComputedStyle(el).height,parent:el.parentElement.outerHTML})")
                        assert geometry["height"] == 30, geometry
                        assert plot.locator("line").count() >= 2
                        for bar in plot.locator("rect").all():
                            assert bar.get_attribute("rx") == "0"
                            assert bar.get_attribute("height") == "24"
                    for chart in page.locator(".analytics-horizontal-bars").all():
                        assert chart.locator(".analytics-horizontal-ticks span").count() >= 2
                        assert chart.locator(".analytics-horizontal-value").count() > 0
                    for policy in page.locator('[data-chart="policies"] a.analytics-horizontal-row').all():
                        assert "policy_exact=1" in policy.get_attribute("href")
                        assert "status=" in policy.get_attribute("href")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (tab, theme)
                    page.screenshot(path=str(output / f"{tab}-{theme}.png"), full_page=True)
                live = page.locator("[data-live-screen]")
                expect(live.locator(".analytics-kpi")).to_have_count(6)
                assert "PRIVATE SUBJECT" not in live.inner_text()
                assert "secret@example.invalid" not in live.inner_text()
                assert live.locator('[data-flow-particle]').count() == 72
                before = len(polls)
                page.wait_for_timeout(5300)
                assert len(polls) > before
                expect(page.locator("[data-live-status]")).to_have_text("● LIVE")
                page.get_by_role("button", name="Полноэкранный режим", exact=True).click()
                page.wait_for_function("document.fullscreenElement !== null")
                page.screenshot(path=str(output / f"fullscreen-{theme}.png"))
                page.get_by_role("button", name="Выйти из полноэкранного режима", exact=True).click()
                page.wait_for_function("document.fullscreenElement === null")
            page.route("**/*live_data=1", lambda route: route.abort())
            page.wait_for_timeout(5300)
            expect(page.locator("[data-live-status]")).to_have_class("analytics-live-status stale")
            page.unroute("**/*live_data=1")
            page.wait_for_timeout(5300)
            expect(page.locator("[data-live-status]")).to_have_text("● LIVE")
            page.locator('#workspace-navigation a[href^="/messages/"]').click()
            expect(page.locator("tbody tr")).to_have_count(50)
            before = len(polls)
            page.wait_for_timeout(5300)
            assert len(polls) == before, "Live polling continued after HTMX navigation"
            for theme in ("light", "dark"):
                page.evaluate("theme=>document.documentElement.dataset.theme=theme", theme)
                for path in ("messages", "incidents"):
                    page.goto(self.live_server_url + f"/{path}/?status=&range=24")
                    page.wait_for_timeout(300)
                    if page.locator("html").get_attribute("data-theme") != theme:
                        page.get_by_role("button", name="Переключить тему", exact=True).click()
                    expect(page.locator("html")).to_have_attribute("data-theme", theme)
                    headers = page.locator("thead th").all_text_contents()
                    assert headers[3].strip().startswith("Риск"), headers
                    assert headers[4].strip() == "Статус", headers
                    assert not any("Источник / направление" in text for text in headers)
                    expect(page.locator("tbody .mail-direction").first).to_be_visible()
                    page.get_by_role("columnheader", name="Риск").get_by_role("link").click()
                    expect(page.locator('th[aria-sort="descending"]')).to_be_visible()
                    page.wait_for_timeout(300)
                    handle = page.locator("thead th").nth(2).locator(".table-resize-handle")
                    handle.scroll_into_view_if_needed()
                    box = handle.bounding_box()
                    old = page.locator("colgroup col").nth(2).evaluate("el=>parseFloat(el.style.width)")
                    page.mouse.move(box["x"]+box["width"]/2, box["y"]+box["height"]/2)
                    page.mouse.down()
                    page.mouse.move(box["x"]+box["width"]/2+40, box["y"]+box["height"]/2)
                    page.mouse.up()
                    page.reload()
                    expect(page.locator("html")).to_have_attribute("data-theme", theme)
                    actual = page.locator("colgroup col").nth(2).evaluate("el=>parseFloat(el.style.width)")
                    assert actual >= old+35, (path, theme, old, actual, page.evaluate("JSON.stringify(localStorage)"))
                    page.screenshot(path=str(output / f"{path}-{theme}.png"), full_page=True)
            picker = page.locator("[data-analyst-categories]")
            picker.locator("summary").click()
            picker.locator("[data-category-search]").fill("тЕЛЕФОН")
            expect(picker.locator('[data-category-option]:visible')).not_to_have_count(0)
            picker.locator(f'input[value="{category.pk}"]').check()
            page.wait_for_timeout(700)
            expect(picker.locator("details")).to_have_attribute("open", "")
            expect(picker.locator("[data-category-search]")).to_have_value("тЕЛЕФОН")
            expect(picker.locator(f'input[value="{category.pk}"]')).to_be_checked()
            page.locator("summary").filter(has_text="Доп. фильтры").click()
            page.get_by_role("combobox", name="Политика", exact=True).fill("Browser policy")
            page.wait_for_timeout(700)
            expect(page.locator("tbody tr")).to_have_count(50)
            page.get_by_role("link", name="Далее", exact=True).click()
            expect(page.locator("tbody tr")).to_have_count(2)
            assert "category=pr110-browser" in page.url
            assert page.evaluate("window.dashboardSwaps") > 0
            assert not errors, errors
            browser.close()
