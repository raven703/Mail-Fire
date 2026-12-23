"""Bounded HTTP-to-Unix adapter; no OCR or arbitrary forwarding in the gateway."""
import http.client
import logging
import os
import socket
import subprocess
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

from app.ocr_limits import request_seconds

LIMIT = 70 * 1024**2
# This gateway buffers requests; bound simultaneous large bodies separately
# from the backend's waiting queue. Health checks have their own small pool.
CAPACITY = int(os.environ.get("MICE_SURYA_GATEWAY_CONCURRENCY", "2"))
if not 1 <= CAPACITY <= 3:
    raise ValueError("Invalid Surya gateway concurrency")
slots = threading.BoundedSemaphore(CAPACITY)
health_slots = threading.BoundedSemaphore(2)


class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.environ.get("MICE_PARSER_UNIX_SOCKET", "/run/surya/parser.sock"))


class Handler(BaseHTTPRequestHandler):
    def relay(self):
        if self.command == 'GET' and self.path == '/resources':
            try:
                result = subprocess.run(['sh', '/run/mice-resource-probe.sh', 'print'],
                                        capture_output=True, timeout=3, check=True)
            except (OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(result.stdout)))
            self.end_headers()
            self.wfile.write(result.stdout)
            return
        backend_resources = self.command == 'GET' and self.path == '/resources/backend'
        if (self.command, self.path) not in {
            ("POST", "/parse"), ("GET", "/health"), ("GET", "/health?provider=surya")
        } and not backend_resources:
            self.send_error(404)
            return
        gate = slots if self.command == "POST" else health_slots
        if not gate.acquire(blocking=False):
            logging.getLogger(__name__).warning("Surya gateway status=503 reason=queue_full")
            self.send_response(503)
            self.send_header("X-Parser-Reason", "queue_full")
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        try:
            self.connection.settimeout(request_seconds("surya") + 5)
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400)
                return
            if self.headers.get("Transfer-Encoding") or not 0 <= size <= LIMIT:
                self.send_error(413)
                return
            body = self.rfile.read(size)
            if len(body) != size:
                self.send_error(400)
                return
            with closing(Connection("localhost", timeout=request_seconds("surya"))) as conn:
                headers = {"Content-Type": "application/json"}
                if self.headers.get("X-Mice-OCR-Priority") == "background":
                    headers["X-Mice-OCR-Priority"] = "background"
                conn.request(self.command, '/resources' if backend_resources else self.path, body, headers)
                response = conn.getresponse()
                data = response.read(LIMIT + 1)
                if len(data) > LIMIT:
                    raise ValueError("Oversized OCR response")
                self.send_response(response.status)
                self.send_header("Content-Type", "text/plain" if backend_resources else "application/json")
                self.send_header("Content-Length", str(len(data)))
                reason = response.getheader("X-Parser-Reason")
                if reason in {"queue_full", "busy", "sandbox_timeout", "sandbox_failed", "internal_error"}:
                    self.send_header("X-Parser-Reason", reason)
                if response.status in {429, 503, 504}:
                    self.send_header("Retry-After", "5")
                self.end_headers()
                self.wfile.write(data)
        except (OSError, ValueError, http.client.HTTPException):
            self.send_error(503)
        finally:
            gate.release()

    do_GET = relay
    do_POST = relay

    def log_message(self, *args):
        pass


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    Server(("0.0.0.0", 8090), Handler).serve_forever()