from datetime import timedelta
import os
from pathlib import Path
from unittest import skipUnless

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

    def test_flow_is_disjoint_and_delivery_not_double_counted(self):
        one = self.mail(1, risk=80)
        MailEvent.objects.create(message=one, source="test", source_key="duplicate", direction="OUTBOUND")
        self.mail(2, direction="INTERNAL")
        self.mail(3, status="FAILED", risk=75)
        self.mail(4, status="PENDING")
        rows=cohort(self.now-timedelta(days=1), self.now)
        f=flow_counts(rows)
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
        self.assertEqual(len(queries), 7)
        self.assertLessEqual(len(data["traffic"]), 61)
        self.assertLessEqual(len(data["events"]), 12)
        self.assertEqual(len({event["id"] for event in data["events"]}), len(data["events"]))
        self.assertTrue(data["updated"].endswith("+00:00"))
        self.assertTrue(all(row["t"].endswith("+00:00") for row in data["traffic"]))
        for query in queries:
            self.assertTrue(query["sql"].lstrip().upper().startswith("SELECT"))
            self.assertNotIn('"messages"."subject"', query["sql"])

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


@skipUnless(os.environ.get("MICE_DASHBOARD_BROWSER_TEST") == "1", "targeted browser opt-in")
class AnalyticsDashboardBrowserTests(StaticLiveServerTestCase):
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
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (tab, theme)
                    page.screenshot(path=str(output / f"{tab}-{theme}.png"), full_page=True)
                live = page.locator("[data-live-screen]")
                expect(live.locator(".analytics-kpi")).to_have_count(4)
                assert "PRIVATE SUBJECT" not in live.inner_text()
                assert "secret@example.invalid" not in live.inner_text()
                assert live.locator(".analytics-flow-pulse").count() > 0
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
