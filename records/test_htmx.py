from pathlib import Path
from html.parser import HTMLParser
from types import SimpleNamespace
import re

from django.conf import settings
from django.http import HttpResponseRedirect
from django.template.loader import get_template
from django.template.loader import render_to_string
from django.urls import reverse
from django.test import RequestFactory, SimpleTestCase

from records.middleware import PrivateResponseMiddleware


class HTMXTests(SimpleTestCase):
    def test_sidebar_urls_ignore_section_filters(self):
        source = (Path(settings.BASE_DIR) / 'templates/identity/base.html').read_text()
        routes = re.findall(r"route='([^']+)'", source)
        for route in routes:
            for query in ('Угро', 'угроза взрыва', 'a&b/?q=тест', 'q=%D0%A3&page=2', ''):
                with self.subTest(route=route, query=query):
                    request = RequestFactory().get('/categories/', {'q': query})
                    request.resolver_match = SimpleNamespace(url_name=route)
                    html = render_to_string('identity/_nav_item.html', {
                        'request': request, 'route': route, 'query': query, 'title': 'Раздел'})
                    self.assertIn('href="' + reverse(route) + '"', html)
                    self.assertIn('aria-current="page"', html)

    def test_shell_navigation_is_outside_filter_forms_and_boosted(self):
        class ShellParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.forms = 0
                self.navigation = None

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'form':
                    self.forms += 1
                if attrs.get('id') == 'workspace-navigation':
                    self.navigation = (self.forms, attrs)

            def handle_endtag(self, tag):
                if tag == 'form':
                    self.forms -= 1

        request = RequestFactory().get('/categories/', {'q': 'Угро'})
        request.user = SimpleNamespace(is_authenticated=True, pk='test', username='test')
        parser = ShellParser()
        parser.feed(render_to_string('identity/base.html', {'request': request, 'query': 'Угро'}))
        forms, attrs = parser.navigation
        self.assertEqual(forms, 0)
        self.assertEqual(attrs['hx-boost'], 'true')
        self.assertEqual(attrs['hx-target'], '#mice-content')
        self.assertNotIn('hx-include', attrs)
        self.assertNotIn('hx-vals', attrs)

    def test_login_redirect_reloads_shell(self):
        request = RequestFactory().get("/messages/", HTTP_HX_REQUEST="true")
        response = PrivateResponseMiddleware(lambda request: HttpResponseRedirect("/"))(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Redirect"], "/")

    def test_normal_redirect_preserved(self):
        request = RequestFactory().get("/messages/")
        response = PrivateResponseMiddleware(lambda request: HttpResponseRedirect("/"))(request)
        self.assertEqual(response.status_code, 302)

    def test_shell_compiles_and_local_htmx_exists(self):
        get_template("identity/base.html")
        source = (Path(settings.BASE_DIR) / "static/vendor/htmx-2.0.11.min.js").read_text()
        self.assertIn("2.0.11", source)