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


def test_invalid_ocr_concurrency_fails_closed():
    env = dict(os.environ, OCR_BACKEND="rapidocr", MICE_UNIFIED_ANALYSIS_ENABLED="false",
               MICE_OCR_PARSER_CONCURRENCY="5")
    result = subprocess.run([sys.executable, "-c", "import app.parser_service"],
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Invalid OCR concurrency" in result.stderr
