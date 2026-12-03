"""Disposable PostgreSQL/live-server fixture for real external Playwright.

Explicitly opt in: MICE_EDITOR_BROWSER_TEST=1. The ordinary suite skips it.
"""
import os
import time
from pathlib import Path
from unittest import skipUnless

from django.contrib.staticfiles.testing import StaticLiveServerTestCase

from identity.models import User
from records.models import Category, CategoryRule


@skipUnless(os.environ.get('MICE_EDITOR_BROWSER_TEST') == '1', 'external Playwright opt-in')
class CategoryEditorBrowserTests(StaticLiveServerTestCase):
    host = '127.0.0.1'
    port = 18089

    def test_browser_and_database(self):
        User.objects.create_superuser('editor-browser', 'editor-browser-test-password')
        for count in (9, 10, 12):
            category = Category.objects.create(pk=f'RU4-browser-{count}', name=f'RU4 browser {count}', mode='custom')
            for index in range(count):
                CategoryRule.objects.create(category=category, title=f'Правило {index}', kind='keywords',
                                            config={'phrases': ['secret']})
        done = Path('/tmp/mice-editor-browser-done')
        done.unlink(missing_ok=True)
        Path('/tmp/mice-editor-browser-ready').write_text(self.live_server_url)
        for _ in range(240):
            if done.exists():
                break
            time.sleep(1)
        self.assertTrue(done.exists(), 'External Playwright did not finish')
        for count in (9, 10, 12):
            category = Category.objects.get(pk=f'RU4-browser-{count}')
            self.assertEqual(category.match_mode, 'priority')
            self.assertEqual(category.combination['upper'], .91)
            self.assertEqual(category.combination['lower'], .42)
            self.assertEqual(category.combination['support_threshold'], .63)
            self.assertEqual(CategoryRule.objects.filter(category=category, enabled=True).count(), count)
            print(f'PASS DB: {category.pk}: {category.combination}; enabled={count}')