import http.client
import threading
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from app import surya_gateway


class SuryaResourceTests(SimpleTestCase):
    def test_resource_routes_are_bounded_and_distinguish_instances(self):
        server = surya_gateway.Server(('127.0.0.1', 0), surya_gateway.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch('app.surya_gateway.subprocess.run', return_value=SimpleNamespace(stdout=b'instance gateway\n')) as probe, \
                 patch('app.surya_gateway.Connection') as backend:
                backend.return_value.getresponse.return_value.status = 200
                backend.return_value.getresponse.return_value.read.return_value = b'instance backend\n'
                for path, body in [('/resources', b'instance gateway\n'),
                                   ('/resources/backend', b'instance backend\n')]:
                    connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                    connection.request('GET', path)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader('Content-Type'), 'text/plain')
                    self.assertEqual(response.read(), body)
                    connection.close()
                probe.assert_called_once()
                backend.return_value.request.assert_called_once_with('GET', '/resources', b'', {'Content-Type': 'application/json'})
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                connection.request('GET', '/resources/arbitrary')
                self.assertEqual(connection.getresponse().status, 404)
                connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)