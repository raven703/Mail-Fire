"""Targeted browser checks; called only by a disposable Django test live server."""
import sys
import os
import re
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


def main():
    base, message, incident, category = sys.argv[1:]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, **(
            {"executable_path": os.environ["MICE_BROWSER_EXECUTABLE"]}
            if os.environ.get("MICE_BROWSER_EXECUTABLE") else {}))
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def login(username):
            page.goto(base + "/login/")
            page.locator("[name=username]").fill(username)
            page.locator("[name=password]").fill("browser-test-password-long")
            page.get_by_role("button", name="Войти", exact=True).click()
            page.wait_for_url("**/overview/")

        login("read-state-browser")
        page.goto(f"{base}/categories/{category}/?edit=1")
        editor = page.locator("dialog[data-editor][open]")
        expect(editor.locator(".editor-dialog-header [name=active]")).to_be_checked()
        editor.locator("[name=name]").fill("Unsaved name")
        editor.locator("[data-category-help]").click()
        help_dialog = page.locator("[data-category-help-dialog]")
        expect(help_dialog).to_be_visible()
        expect(help_dialog).to_contain_text("priority")
        expect(help_dialog).to_contain_text("Пороги обнаружения")
        page.keyboard.press("Escape")
        expect(help_dialog).not_to_be_visible()
        expect(editor).to_be_visible()
        expect(editor.locator("[name=name]")).to_have_value("Unsaved name")
        editor.locator("[data-category-help]").click()
        help_dialog.locator("[data-help-close]").first.click()
        for mode in ("any", "all", "priority"):
            editor.locator("[name=match_mode]").select_option(mode)
            if mode == "priority":
                expect(editor.locator("[data-priority-fields]")).to_be_visible()
        editor.get_by_role("tab", name="Правила").click()
        expect(editor.locator(".category-rule-form")).to_have_count(12)
        toggle = editor.locator("[data-toggle-rule]").first
        for state in ("true", "false"):
            expect(toggle).to_have_attribute("aria-checked", state)
            toggle.hover()
            color = toggle.evaluate("el => getComputedStyle(el).backgroundColor")
            assert color not in ("transparent", "rgba(0, 0, 0, 0)"), color
            assert toggle.evaluate("el => getComputedStyle(el).opacity") == "1"
            toggle.click()
        page.set_viewport_size({"width": 390, "height": 844})
        assert editor.evaluate("el => el.getBoundingClientRect().width") <= 390
        page.set_viewport_size({"width": 1280, "height": 800})

        for path, identifier, label in (("messages", message, "Дата"), ("incidents", incident, "Время")):
            page.goto(f"{base}/{path}/?status=&range=24&page=2")
            expect(page.locator("tbody tr")).to_have_count(2)
            page.get_by_role("columnheader", name=label).get_by_role("link").click()
            expect(page.locator('th[aria-sort="ascending"]')).to_be_visible()
            assert "page" not in parse_qs(urlparse(page.url).query)
            expect(page.locator("tbody tr")).to_have_count(50)
            page.goto(f"{base}/{path}/?status=&range=24&q=Read+state+1")
            page.get_by_role("columnheader", name=label).get_by_role("link").click()
            assert parse_qs(urlparse(page.url).query)["q"] == ["Read state 1"]
            expect(page.locator("tbody tr")).to_have_count(11)
            page.goto(f"{base}/{path}/?status=&range=24")
            target = page.locator(f'tbody tr:has(a[href="/{path}/{identifier}/"])')
            expect(target).to_have_class(re.compile(r"unread-row"))
            assert "inset" in target.locator("td").first.evaluate("el => getComputedStyle(el).boxShadow")
            target.locator(f'a[href="/{path}/{identifier}/"]').first.click()
            page.wait_for_url(f"**/{path}/{identifier}/")
            page.goto(f"{base}/{path}/?status=&range=24")
            expect(target).not_to_have_class(re.compile(r"unread-row"))
            page.reload()
            expect(target).not_to_have_class(re.compile(r"unread-row"))
        page.context.clear_cookies()
        login("read-state-browser")
        page.goto(base + "/incidents/?status=&range=24")
        expect(page.locator(f'tr:has(a[href="/incidents/{incident}/"])')).not_to_have_class(re.compile(r"unread-row"))
        page.context.clear_cookies()
        login("read-state-browser-other")
        for path, identifier in (("messages", message), ("incidents", incident)):
            page.goto(f"{base}/{path}/?status=&range=24")
            expect(page.locator(f'tr:has(a[href="/{path}/{identifier}/"])')).to_have_class(re.compile(r"unread-row"))
        assert not errors, errors
        browser.close()
        print("PASS: help, retained fields, compact editor, hover, date sorting, filters, pagination, personal persistent read markers")


if __name__ == "__main__":
    main()