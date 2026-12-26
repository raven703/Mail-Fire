"""Secret-free parser broker. Only bounded mail/extraction operations are exposed."""

import base64
import json
import os
import subprocess
import threading
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

from app.ocr_limits import request_seconds

def local_call(*args, **kwargs):
    # Keep HTTP admission tests and the coordinator free of parser-only imports.
    from app.sandbox import local_call as sandbox_call
    return sandbox_call(*args, **kwargs)

LIMIT = 70 * 1024**2
UNIFIED = os.environ.get("MICE_UNIFIED_ANALYSIS_ENABLED", "false").lower() == "true"
# OCR services must not enable unified analysis merely to get more slots.
OCR_BACKEND = os.environ.get("OCR_BACKEND", "disabled").lower()
if not UNIFIED and OCR_BACKEND in {"rapidocr", "tesseract", "surya"}:
    key = "MICE_SURYA_CONCURRENCY" if OCR_BACKEND == "surya" else "MICE_OCR_PARSER_CONCURRENCY"
    CONCURRENCY = int(os.environ.get(key, "1"))
    WAITING = int(os.environ.get("MICE_OCR_QUEUE_SIZE", "3"))
    WAIT = float(os.environ.get("MICE_OCR_SLOT_WAIT_SECONDS", "5"))
    # OCR-parser uses the same slot ceiling as the unified parser.
    # Surya has its own independent backend capacity limit.
    maximum = 4 if OCR_BACKEND == "surya" else 32
    if not 1 <= CONCURRENCY <= maximum:
        raise ValueError("Invalid OCR concurrency")
else:
    CONCURRENCY = int(os.environ.get("MICE_PARSER_CONCURRENCY", "2")) if UNIFIED else 1
    WAITING = int(os.environ.get("MICE_PARSER_QUEUE_SIZE", "3"))
    WAIT = float(os.environ.get("MICE_PARSER_SLOT_WAIT_SECONDS", "5"))
if not 1 <= CONCURRENCY <= 32 or not 0 <= WAITING <= 32 or not 0 <= WAIT <= 30:
    raise ValueError("Invalid parser admission limits")
slots = threading.BoundedSemaphore(CONCURRENCY)
admission = threading.BoundedSemaphore(CONCURRENCY + WAITING)
preview_slot = threading.BoundedSemaphore(1)
background = threading.BoundedSemaphore(max(1, CONCURRENCY - 1))
# Reserve one slot for small messages during large mail bursts.
large_mail = threading.BoundedSemaphore(max(1, CONCURRENCY - 1))
broker = None

def busy(handler):
    handler.send_response(503)
    handler.send_header("Retry-After", "5")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


class Handler(BaseHTTPRequestHandler):
    def parser_error(self, status, reason):
        payload = json.dumps({"error": reason}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Parser-Reason", reason)
        if status in {429, 503, 504}:
            self.send_header("Retry-After", "5")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(payload)
        logging.getLogger(__name__).warning("parser status=%d reason=%s", status, reason)

    def do_GET(self):
        if self.path.startswith("/health?provider="):
            from importlib.metadata import version
            from app.config import settings
            provider = self.path.partition("=")[2]
            allowed = {"surya"} if settings().ocr_backend == "surya" else {"rapidocr", "tesseract"}
            if provider not in allowed:
                self.send_error(503)
                return
            import os
            from pathlib import Path
            model = {"surya": "surya-ocr-2.5",
                     "rapidocr": "cyrillic_PP-OCRv5_rec_mobile", "tesseract": "rus+eng"}[provider]
            if provider == "surya":
                ready = all(Path(os.environ.get(key, "/missing")).is_file()
                            for key in ("SURYA_GGUF_LOCAL_MODEL_PATH", "SURYA_GGUF_LOCAL_MMPROJ_PATH"))
            elif provider == "tesseract":
                ready = __import__("shutil").which("tesseract") is not None and all(Path("/usr/share/tesseract-ocr/5/tessdata", lang + ".traineddata").is_file() for lang in ("rus", "eng"))
            else:
                import rapidocr
                ready = Path(rapidocr.__file__).parent.joinpath("models/cyrillic_PP-OCRv5_rec_mobile.onnx").is_file()
            payload = json.dumps({"version": subprocess.check_output(["tesseract", "--version"], timeout=3, text=True).splitlines()[0].split()[1] if provider == "tesseract" else version("surya-ocr" if provider == "surya" else provider),
                                  "model": model, "device": os.environ.get("TORCH_DEVICE", "cpu") if provider == "surya" else "cpu"}).encode()
            self.send_response(200 if ready else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path == "/resources":
            try:
                result = subprocess.run(
                    ["sh", "/run/mice-resource-probe.sh", "print"],
                    capture_output=True, timeout=3, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(result.stdout)))
            self.end_headers()
            self.wfile.write(result.stdout)
            return
        if self.path == "/health" and UNIFIED and (broker is None or broker.process.poll() is not None):
            self.send_error(503)
            return
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def do_POST(self):
        if self.path not in {"/parse", "/analyze"}:
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if self.path == "/analyze" and not UNIFIED:
            self.send_error(404)
            return
        if not 0 < size <= (96 * 1024**2 if self.path == "/analyze" else LIMIT):
            self.send_error(413)
            return
        preview = self.path == "/parse" and self.headers.get("X-Mice-Parser-Operation") == "preview"
        if preview and size > 28 * 1024**2:  # Base64 envelope for the web viewer's 20 MiB input.
            self.send_error(413)
            return
        request_admission = preview_slot if preview else admission
        if not request_admission.acquire(blocking=False):
            self.parser_error(429, "queue_full")
            return
        # Short bounded wait absorbs contention without allocating request bodies.
        deep = not preview and self.headers.get("X-Mice-OCR-Priority") == "background"
        if deep and not background.acquire(blocking=False):
            request_admission.release()
            self.parser_error(429, "queue_full")
            return
        large = self.path == "/analyze" and size >= 24 * 1024**2 and CONCURRENCY > 1
        if large and not large_mail.acquire(blocking=False):
            if deep:
                background.release()
            request_admission.release()
            self.parser_error(429, "queue_full")
            return
        if not preview and not slots.acquire(timeout=0 if deep else WAIT):
            if large:
                large_mail.release()
            if deep:
                background.release()
            request_admission.release()
            self.parser_error(503, "busy")
            return
        try:
            self.connection.settimeout(30 if preview else request_seconds(OCR_BACKEND) if OCR_BACKEND != "disabled" else 650)
            body = self.rfile.read(size)
            request = json.loads(body)
            del body
            if not isinstance(request, dict):
                raise ValueError("Expected request object")
            if preview and request.get("operation") != "preview":
                raise ValueError("Invalid preview operation")
            if self.path == "/analyze":
                if not UNIFIED or broker is None:
                    self.send_error(422, "Unified analysis disabled")
                    return
                from app.analysis_broker import AnalysisRejected, AnalysisUnavailable, OCRUnavailable
                try:
                    if (not isinstance(request.get("original"), str) or not isinstance(request.get("configuration"), dict)
                            or type(request.get("ocr_enabled")) is not bool):
                        raise ValueError("Invalid analysis request")
                    from app.analysis_ipc import encode_frame
                    payload = encode_frame(broker.analyze(request))
                except AnalysisRejected as exc:
                    reason = str(exc)
                    self.parser_error(422, reason if reason in {"sandbox_timeout", "sandbox_memory_limit", "sandbox_failed"} else "input_rejected")
                    return
                except OCRUnavailable as exc:
                    reason = exc.reason if exc.reason in {
                        "ocr_queue_full", "ocr_busy", "ocr_timeout", "ocr_failed", "ocr_transport",
                    } else "ocr_unavailable"
                    self.parser_error(503, reason)
                    return
                except AnalysisUnavailable:
                    self.parser_error(503, "busy")
                    return
                from app.config import settings
                if len(payload) > settings().parser_response_bytes:
                    raise ValueError("Parser response limit")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if size > LIMIT:
                self.send_error(413)
                return
            if request.get("operation") not in {
                "detect",
                "detection_evidence",
                "regex",
                "dataset_import",
                "upload_members", "upload_members_partial",
                "mail",
                "extract",
                "extract_native",
                "probe",
                "scan",
                "scan_configured",
                "preview",
                "attachment_manifest",
                "visual_pages",
                "ocr_page",
            }:
                raise ValueError("Unsupported operation")
            data = base64.b64decode(request.pop("data"), validate=True)
            provider = request.get("provider")
            if provider is not None:
                from app.config import settings
                allowed = {"surya"} if settings().ocr_backend == "surya" else {"rapidocr", "tesseract"}
                if provider not in allowed:
                    raise ValueError("Unsupported provider")
            kwargs = {"provider": provider, "force_ocr": request.get("force_ocr") is True}
            if request["operation"] == "preview":
                kwargs["timeout"] = 30
            if request["operation"] == "ocr_page":
                if OCR_BACKEND not in {"rapidocr", "tesseract", "surya"} or provider is None:
                    raise ValueError("OCR service required")
                seconds = request.get("page_seconds")
                options = request.get("options")
                if type(seconds) is not int or not 1 <= seconds <= 120 or not isinstance(options, dict):
                    raise ValueError("Invalid OCR limits")
                cpu = options.get("cpu_budget")
                if type(cpu) is not int or not 1 <= cpu <= 1200:
                    raise ValueError("Invalid OCR CPU limit")
                kwargs.update(timeout=seconds, options=options)
            name = request.get("name", "")[:1024]
            from pathlib import PurePosixPath
            legacy = request["operation"] in {"extract", "extract_native"} and PurePosixPath(name.lower()).suffix in {".doc", ".xls", ".ppt"}
            if legacy:
                from app.legacy_office import convert, failure
                import httpx
                try:
                    data, name = convert(data, name)
                except (ValueError, httpx.HTTPError):
                    result = failure()
                else:
                    result = local_call(request["operation"], data, name, **kwargs)
                    result["details"]["legacy_office_converted"] = True
                    if name.endswith(".pdf"):
                        result["details"]["legacy_office_pdf_fallback"] = True
            else:
                result = local_call(request["operation"], data, name, **kwargs)
            if request["operation"] == "mail":
                result["attachments"] = [
                    [n, m, base64.b64encode(d).decode()] for n, m, d in result["attachments"]
                ]
            if request["operation"] == "regex":
                result = {"spans": result}
            payload = json.dumps(result).encode()
            from app.config import settings

            if len(payload) > settings().parser_response_bytes:
                raise ValueError("Parser response limit")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except subprocess.TimeoutExpired:
            self.parser_error(504, "sandbox_timeout")
        except MemoryError:
            self.parser_error(503, "sandbox_memory_limit")
        except (ValueError, KeyError, TypeError):
            self.parser_error(422, "input_rejected")
        except (RuntimeError, OSError):
            self.parser_error(503, "sandbox_failed")
        except Exception:
            self.parser_error(500, "internal_error")
        finally:
            if not preview:
                slots.release()
            if large:
                large_mail.release()
            if deep:
                background.release()
            request_admission.release()

    def log_message(self, *args):
        pass  # Do not log filenames, message bodies or raw request content.


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 8


if __name__ == "__main__":
    if UNIFIED:
        from app.analysis_broker import AnalysisBroker
        import atexit
        broker = AnalysisBroker()
        atexit.register(broker.close)
    unix_socket = os.environ.get("MICE_PARSER_UNIX_SOCKET")
    if unix_socket:
        import socket
        from pathlib import Path

        class UnixServer(Server):
            address_family = socket.AF_UNIX

            def server_bind(self):
                # HTTPServer.server_bind assumes an INET host/port tuple.
                self.socket.bind(self.server_address)
                self.server_name, self.server_port = "localhost", 0

        Path(unix_socket).unlink(missing_ok=True)
        server = UnixServer(unix_socket, Handler)
        os.chmod(unix_socket, 0o660)
        server.serve_forever()
    else:
        Server(("0.0.0.0", 8090), Handler).serve_forever()
