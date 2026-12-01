"""Gateway admission and exact Unix forwarding contract, without model loads."""
import http.client
import threading

from app import surya_gateway


def test_gateway_forward_and_reject(monkeypatch):
    calls = []

    class Response:
        status = 200

        def read(self, limit):
            return b'{"text":"ok"}'

    class Connection:
        def __init__(self, host, timeout):
            pass

        def request(self, method, path, body, headers):
            calls.append((method, path, body))

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(surya_gateway, "Connection", Connection)
    server = surya_gateway.Server(("127.0.0.1", 0), surya_gateway.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request("POST", "/parse", b"{}")
        response = conn.getresponse()
        assert response.status == 200
        assert response.read() == b'{"text":"ok"}'
        conn.close()
        assert calls == [("POST", "/parse", b"{}")]
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request("GET", "/arbitrary")
        assert conn.getresponse().status == 404
        conn.close()
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request("POST", "/parse", headers={"Content-Length": str(surya_gateway.LIMIT + 1)})
        assert conn.getresponse().status == 413
        conn.close()
        assert len(calls) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)