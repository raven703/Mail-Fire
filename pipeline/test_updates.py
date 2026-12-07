from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase

from pipeline.views import operations


class UpdateStatusTests(SimpleTestCase):
    def test_update_manifest_requires_administrator(self):
        request = RequestFactory().get('/operations/', {'tab': 'updates', 'download': 'manifest'})
        request.user = SimpleNamespace(is_authenticated=True,
                                      has_perm=lambda name: name == 'identity.access_mice')
        self.assertEqual(operations(request).status_code, 403)

    def test_update_manifest_uses_published_inventory_without_docker(self):
        request = RequestFactory().get('/operations/', {'tab': 'updates', 'download': 'manifest'})
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda name: True)
        with patch('pipeline.views.Setting.objects') as settings:
            settings.filter.return_value.values_list.return_value.first.return_value = {
                'inventory': {'version': 2, 'release': 'verified'}}
            response = operations(request)
        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {'version': 2, 'release': 'verified'})