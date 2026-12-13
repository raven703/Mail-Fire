import re
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import Mock

from django.http import QueryDict
from django.conf import settings
from django.template.loader import get_template, render_to_string
from django.test import SimpleTestCase

from records.ui_filters import filter_dates, pagination_query


class NativeUIParityTests(SimpleTestCase):
    def test_record_headers_preserve_tabs_dialogs_and_navigation(self):
        class Structure(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.ids = []
                self.tabs = []
                self.dialog_in_header = False

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("id"):
                    self.ids.append(attrs["id"])
                if attrs.get("role") == "tab":
                    self.tabs.append(attrs)
                if tag == "dialog" and any("record-sticky-header" in classes for _, classes in self.stack):
                    self.dialog_in_header = True
                if tag not in {"input", "link", "meta", "br", "hr", "img", "path", "circle"}:
                    self.stack.append((tag, attrs.get("class", "")))

            def handle_endtag(self, tag):
                for index in range(len(self.stack) - 1, -1, -1):
                    if self.stack[index][0] == tag:
                        self.stack = self.stack[:index]
                        break

        message = SimpleNamespace(pk="m", subject="Long subject " * 20, recipients=[], headers={},
                                  content=SimpleNamespace(text="", analysis={}), content_id=None)
        incident = SimpleNamespace(pk="i", message_id="m", message=message, risk=0, policy_hits=[], status="NEW")
        context = {"message": message, "incident": incident, "initial_tab": "message-conversation",
                   "conversation_count": 1, "overview": {}, "processing": {},
                   "perms": {"identity": {"view_originals": True, "administer": True, "investigate": True}}}
        for name in ("message", "incident"):
            with self.subTest(page=name):
                html = render_to_string(f"records/{name}.html", context)
                parser = Structure()
                parser.feed(html)
                self.assertEqual(len(parser.ids), len(set(parser.ids)))
                self.assertFalse(parser.dialog_in_header)
                self.assertIn("record-sticky-header", html)
                self.assertIn("data-workspace-back", html)
                for tab in parser.tabs:
                    self.assertIn(tab["aria-controls"], parser.ids)
                    self.assertEqual(tab["aria-controls"], tab["data-tab"])
                if name == "message":
                    self.assertIn('data-initial-tab="message-conversation"', html)
                    self.assertIn('id="message-conversation"', html)

    def test_sticky_header_uses_theme_tokens_and_bounded_measured_offset(self):
        css = (settings.BASE_DIR / "static/mice/analyst_cards.css").read_text()
        sticky = css.split("/* Only the two record cards:")[1]
        for token in ("var(--card)", "var(--border)", "var(--bg)", "record-header-static",
                      "scroll-margin-top", "max-width: 650px", "max-height: 580px"):
            self.assertIn(token, sticky)
        self.assertNotRegex(sticky, r"#[0-9a-fA-F]{3,8}\b")
        script = (settings.BASE_DIR / "static/mice/workspace-controls.js").read_text()
        for token in ("ResizeObserver", "--record-top-offset", "--record-scroll-offset",
                      "window.innerHeight - offset", "recordHeaderObserver?.disconnect()",
                      "htmx:afterSettle", "group.dataset.initialTab"):
            self.assertIn(token, script)

    def test_message_list_shows_first_three_recipients_and_total_count(self):
        for count in (0, 1, 3, 4, 105):
            addresses = [f"recipient{index}@example.test" for index in range(count)]
            message = SimpleNamespace(pk="preview", sender="sender@example.test", recipients=addresses)
            for originals in (True, False):
                with self.subTest(count=count, originals=originals):
                    html = render_to_string("records/messages.html", {
                        "page": [message], "perms": {"identity": {"view_originals": originals}},
                    })
                    if originals:
                        preview = html.split('<span class="table-secondary">', 1)[1].split('</span>', 1)[0]
                        expected = ", ".join(addresses[:3])
                        if count > 3:
                            expected += f" (+{count})"
                        self.assertEqual(preview, expected)
                        for address in addresses[3:]:
                            self.assertNotIn(address, html)
                    else:
                        self.assertNotIn("sender@example.test", html)
                        for address in addresses:
                            self.assertNotIn(address, html)
                    self.assertEqual(message.recipients, addresses)

    def test_all_web_templates_compile(self):
        root = settings.BASE_DIR / "templates"
        for path in root.rglob("*.html"):
            with self.subTest(template=str(path.relative_to(root))):
                get_template(str(path.relative_to(root)))

    def test_reference_button_stylesheet_is_versioned_and_loaded_last(self):
        html = render_to_string("identity/base.html")
        styles = re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)
        self.assertRegex(styles[-1], r'button_template_style\.css\?v=[0-9a-f]{16}$')
        css = (settings.BASE_DIR / "static/mice/button_template_style.css").read_text()
        for declaration in ("--button-template-height: 38px", "--button-template-radius: 10px",
                            "white-space: normal", "word-break: normal", "overflow-wrap: normal",
                            ":focus-visible", "aria-disabled", "prefers-reduced-motion"):
            self.assertIn(declaration, css)
        self.assertNotIn("text-overflow: ellipsis", css)
        self.assertNotIn("overflow: hidden", css)

    def test_standalone_action_links_use_reference_button_class(self):
        class ActionLinks(HTMLParser):
            def __init__(self):
                super().__init__()
                self.links = []

            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    self.links.append(dict(attrs))

        actions = {"?edit=", "?history=", "?archived=", "?export=", "?training=", "?page="}
        for path in (settings.BASE_DIR / "templates").rglob("*.html"):
            # Mask Django syntax before HTML parsing: expressions can contain > or quotes.
            source = re.sub(r"{%.*?%}|{{.*?}}", "DYNAMIC", path.read_text(), flags=re.S)
            parser = ActionLinks()
            parser.feed(source)
            for link in parser.links:
                href = link.get("href", "")
                if any(href.startswith(prefix) for prefix in actions):
                    with self.subTest(template=str(path), href=href):
                        self.assertIn("action-button", link.get("class", "").split())

    def test_changed_templates_compile(self):
        for name in ("records/message.html", "records/messages.html", "records/incidents.html",
                     "records/overview.html", "pipeline/operations.html", "records/_message_tabs.html",
                     "policy_engine/catalog.html", "records/reanalysis.html", "records/_risk_panels.html",
                     "records/_analytics.html", "pipeline/_resource_history.html", "records/attachment.html"):
            get_template(name)

    def test_evidence_cards_escape_saved_content(self):
        html = render_to_string("records/_evidence.html", {"findings": [{
            "category": "SECRET", "risk": 80, "excerpt": "<script>secret</script>",
            "rule_id": "rule-1", "version": "v1", "confidence": 0,
        }]})
        self.assertIn("evidence-card", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("rule-1", html)

    def test_viewer_has_original_tabs_and_passive_fallback(self):
        attachment = SimpleNamespace(pk="attachment", message_id="message", name="file.pdf", mime="application/pdf",
                                     status="ANALYZED", text="saved-text", blob_sha_ref=SimpleNamespace(size=12))
        html = render_to_string("records/attachment.html", {"attachment": attachment, "findings": []})
        for value in ("viewer-original", "viewer-text", "viewer-evidence", "data-document-viewer", "saved-text"):
            self.assertIn(value, html)
        html = render_to_string("records/attachment.html", {"attachment": attachment, "text_preview": True})
        self.assertNotIn("data-document-viewer", html)

    def test_pagination_preserves_all_filter_values(self):
        query = pagination_query(QueryDict("category=A&category=B&start=2026-11-01T12%3A00&page=2"))
        self.assertIn("category=A&category=B", query)
        self.assertNotIn("page=", query)

    def test_bad_date_is_ignored_and_valid_date_applied(self):
        rows = Mock()
        self.assertIs(filter_dates(rows, {"start": "not-a-date"}), rows)
        rows.filter.assert_not_called()
        filter_dates(rows, {"start": "2026-11-01T12:00"})
        self.assertIsNotNone(rows.filter.call_args.kwargs["created_at__gte"].tzinfo)

    def test_message_tabs_do_not_expose_content_without_permission(self):
        message = SimpleNamespace(pk="message", content=SimpleNamespace(text="secret-text", analysis={}), headers={})
        html = render_to_string("records/message.html", {"message": message, "perms": {"identity": {"view_originals": False}}})
        self.assertNotIn("secret-text", html)