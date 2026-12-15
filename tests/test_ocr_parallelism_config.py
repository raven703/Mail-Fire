"""Test admission configuration without loading OCR models."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("backend, unified, expected", [
    ("disabled", "true", (5, 3, 5)),
    ("disabled", "false", (1, 3, 5)),
    ("rapidocr", "false", (2, 10, 30)),
    ("tesseract", "false", (2, 10, 30)),
    ("surya", "false", (1, 10, 30)),
])
def test_admission_is_independent_of_unified_mode(backend, unified, expected):
    env = dict(os.environ, OCR_BACKEND=backend, MICE_UNIFIED_ANALYSIS_ENABLED=unified,
               MICE_PARSER_CONCURRENCY="5", MICE_PARSER_QUEUE_SIZE="3",
               MICE_PARSER_SLOT_WAIT_SECONDS="5", MICE_OCR_PARSER_CONCURRENCY="2",
               MICE_SURYA_CONCURRENCY="1", MICE_OCR_QUEUE_SIZE="10",
               MICE_OCR_SLOT_WAIT_SECONDS="30")
    subprocess.run([sys.executable, "-c",
        "from app import parser_service as p; assert (p.CONCURRENCY, p.WAITING, p.WAIT) == "
        + repr(expected) + "; assert p.broker is None"], env=env, check=True)


@pytest.mark.parametrize("backend", ["rapidocr", "tesseract"])
@pytest.mark.parametrize("count", [5, 6, 8, 32])
def test_extended_ocr_parser_concurrency(backend, count):
    env = dict(os.environ, OCR_BACKEND=backend, MICE_UNIFIED_ANALYSIS_ENABLED="false",
               MICE_OCR_PARSER_CONCURRENCY=str(count), MICE_OCR_QUEUE_SIZE="3",
               MICE_OCR_SLOT_WAIT_SECONDS="5")
    code = ("from app import parser_service as p; "
            f"assert p.CONCURRENCY == {count}; "
            f"assert all(p.slots.acquire(blocking=False) for _ in range({count})); "
            "assert not p.slots.acquire(blocking=False)")
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


@pytest.mark.parametrize("backend, key, count", [
    ("rapidocr", "MICE_OCR_PARSER_CONCURRENCY", "0"),
    ("rapidocr", "MICE_OCR_PARSER_CONCURRENCY", "33"),
    ("tesseract", "MICE_OCR_PARSER_CONCURRENCY", "33"),
    ("surya", "MICE_SURYA_CONCURRENCY", "5"),
])
def test_invalid_ocr_concurrency_fails_closed(backend, key, count):
    env = dict(os.environ, OCR_BACKEND=backend, MICE_UNIFIED_ANALYSIS_ENABLED="false")
    env[key] = count
    result = subprocess.run([sys.executable, "-c", "import app.parser_service"],
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Invalid OCR concurrency" in result.stderr


@pytest.mark.parametrize("status, header, expected", [
    (429, "queue_full", "ocr_queue_full"),
    (503, "busy", "ocr_busy"),
    (504, "sandbox_timeout", "ocr_timeout"),
    (503, "sandbox_failed", "ocr_failed"),
    (503, "untrusted-header", "ocr_unavailable"),
])
def test_broker_keeps_only_safe_ocr_reason(status, header, expected):
    import base64
    from unittest.mock import patch

    import httpx
    from app.analysis_broker import AnalysisBroker, OCRUnavailable

    broker = AnalysisBroker.__new__(AnalysisBroker)
    broker.ocr_url = "http://ocr-parser:8090/parse"
    transport = httpx.MockTransport(lambda request: httpx.Response(
        status, headers={"X-Parser-Reason": header}, content=b"private OCR error"))
    factory = httpx.AsyncClient
    with patch("app.analysis_broker.httpx.AsyncClient",
               side_effect=lambda **kw: factory(transport=transport, **kw)):
        with pytest.raises(OCRUnavailable) as caught:
            broker.ocr({"data": base64.b64encode(b"image").decode(), "name": "private.png"}, 5)
    assert caught.value.reason == expected
    assert "private" not in str(caught.value)
