import io
import json

import pytest

from app.visual_pages import render


def test_pdf_pages_and_crop():
    fitz = pytest.importorskip("pymupdf")
    pytest.importorskip("PIL")
    with fitz.open() as doc:
        for i in range(2):
            page = doc.new_page(width=400, height=600)
            page.insert_text((40, 40), f"Test page {i}")
        raw = doc.tobytes()
    first = render(raw, json.dumps({"name": "sample.pdf", "count": 1}))
    assert not first["errors"]
    assert first["pages"][0]["index"] == 0
    assert first["next"] == 1
    second = render(raw, json.dumps({"name": "sample.pdf", "start": 1, "count": 1,
                                     "crop": [0, 0, .5, .5]}))
    assert not second["errors"]
    assert second["next"] is None
    assert second["pages"][0]["page"] == 2
    assert second["pages"][0]["width"] < first["pages"][0]["width"]


def test_unknown_inline_image_reports_incomplete():
    pytest.importorskip("pymupdf")
    pytest.importorskip("PIL")
    result = render(b"<svg/>", json.dumps({"name": "inline", "mime": "image/svg+xml"}))
    assert result["pages"] == []
    assert "unsupported_visual" in result["errors"]


def test_image_without_extension():
    pytest.importorskip("pymupdf")
    Image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    Image.new("RGB", (100, 100), "white").save(out, "PNG")
    result = render(out.getvalue(), json.dumps({"name": "inline", "mime": "image/png"}))
    assert len(result["pages"]) == 1
    assert not result["errors"]


def test_tiny_image_is_not_an_execution_error():
    pytest.importorskip("pymupdf")
    Image = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    Image.new("RGB", (1, 1), "white").save(out, "JPEG")
    result = render(out.getvalue(), json.dumps({"name": "tracking.jpg"}))
    assert result["pages"] == []
    assert result["errors"] == []
    assert result["skipped"] == [{"index": 0, "reason": "image_too_small"}]
    options = json.dumps({"name": "tracking.jpg", "crop": [0, 0, .1, .1]})
    assert render(out.getvalue(), options) == result
    out = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(out, "JPEG")
    cropped = render(out.getvalue(), options)
    assert cropped["skipped"] == []
    assert cropped["errors"] == ["crop_too_small"]
