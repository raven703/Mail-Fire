"""Run in a Linux parser image, not in the secret-bearing Django worker."""
import base64
import concurrent.futures
import io
import os
import socket
import tempfile
import zipfile
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from app.analysis_status import classify_analysis
from app.extraction import extract
from app.unified_analysis import analyze_message


def mail_payload(subject="test", with_image=True):
    message = EmailMessage()
    message["Subject"] = subject
    message.set_content("body")
    message.add_attachment(b"native", maintype="text", subtype="plain", filename="note.txt")
    if with_image:
        message.add_attachment(b"image", maintype="image", subtype="png", filename="image.png")
    return {"original": base64.b64encode(message.as_bytes()).decode(),
            "configuration": {"settings": {"detectors": {"static_files": False, "secrets": False}},
                              "groups": [], "references": []}, "ocr_enabled": with_image}


def test_mail_native_and_ocr_documents_are_separate():
    ocr = lambda data, name: {"text": "recognized", "status": "ANALYZED", "details": {}}
    with patch("app.detection_evidence.analyze", return_value={"findings": [], "version": "test",
               "engine_errors": [], "skipped_checks": [], "normalization": {}}) as evidence:
        result = analyze_message(mail_payload(), ocr)
    documents = evidence.call_args.args[0]["documents"]
    assert [d["text"].strip() for d in documents] == ["body", "native", "recognized"]
    assert len(result["attachments"]) == 2
    assert result["attachments"][1]["status"] == "ANALYZED"


def test_embedded_mail_reaches_detection_as_attachment():
    forwarded = EmailMessage()
    forwarded["Subject"] = "Forwarded"
    forwarded.set_content("Коммерческая тайна")
    forwarded.add_attachment(b"child document", maintype="text", subtype="plain", filename="note.txt")
    message = EmailMessage()
    message["Subject"] = "Envelope"
    message.set_content("outer message")
    message.add_attachment(forwarded.as_bytes(), maintype="application", subtype="octet-stream",
                           filename="forwarded.eml")
    message.add_attachment(forwarded, filename="native")
    message.add_attachment(forwarded.as_bytes(), maintype="message", subtype="rfc822",
                           filename="encoded.eml")
    message.add_attachment(forwarded.as_bytes(), maintype="message", subtype="rfc822",
                           cte="quoted-printable", filename="quoted.eml")
    payload = mail_payload(with_image=False)
    payload["original"] = base64.b64encode(message.as_bytes()).decode()
    result = analyze_message(payload, None)

    assert result["parsed"]["text"].strip() == "outer message"
    assert [row["name"] for row in result["attachments"]] == [
        "forwarded.eml", "native", "encoded.eml", "quoted.eml",
    ]
    for row in result["attachments"]:
        assert row["status"] == "ANALYZED"
        assert "Коммерческая тайна" in row["text"]
        assert "child document" in row["text"]
        assert any(hit["document_id"] == row["id"] and hit["category"] == "CONFIDENTIAL"
                   for hit in result["evidence"]["findings"])


def test_nested_mail_attachment_failure_cannot_be_skipped_as_optional_ocr():
    forwarded = EmailMessage()
    forwarded["Subject"] = "Forwarded"
    forwarded.set_content("available text")
    forwarded.add_attachment(b"image", maintype="image", subtype="png", filename="scan.png")
    forwarded.add_attachment(b"unknown", maintype="application", subtype="octet-stream", filename="unknown.bin")
    text, status, details = extract(forwarded.as_bytes(), "forwarded.eml", use_ocr=False)

    assert "available text" in text
    assert details["ocr_required"] is True
    assert details["children"] == ["PARTIAL", "UNSUPPORTED"]
    assert classify_analysis([(status, details)], [], [], [], ocr_enabled=False)[0] == "PARTIAL"


def test_archive_limit_preserves_native_text_and_later_mail_attachments():
    import zipfile
    from app.config import settings

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("first.txt", "available archive text")
        stream.writestr("overflow.txt", "outside the archive expansion limit")
    mail = EmailMessage()
    mail["Subject"] = "Archive and native attachment"
    mail.set_content("mail body")
    mail.add_attachment(archive.getvalue(), maintype="application", subtype="zip", filename="test.zip")
    mail.add_attachment(b"available attachment text", maintype="text", subtype="plain", filename="later.txt")
    payload = mail_payload(with_image=False)
    payload["original"] = base64.b64encode(mail.as_bytes()).decode()
    limits = settings().model_copy(update={"max_objects": 3})
    with (patch("app.unified_analysis.settings", return_value=limits),
          patch("app.extraction.settings", return_value=limits)):
        result = analyze_message(payload, None)

    archive_row, later = result["attachments"]
    assert archive_row["status"] == "PARTIAL"
    assert archive_row["text"] == "available archive text"
    assert archive_row["details"]["child_errors"][0]["error"] == "attachment_expansion_limit"
    assert later["status"] == "ANALYZED"
    assert later["text"] == "available attachment text"


def test_unlabelled_gif_in_embedded_mail_uses_ocr():
    image = io.BytesIO()
    Image.new("RGB", (10, 10), "white").save(image, format="GIF")
    forwarded = EmailMessage()
    forwarded["Subject"] = "Forwarded"
    forwarded.set_content("available text")
    forwarded.add_attachment(image.getvalue(), maintype="image", subtype="gif")

    text, status, details = extract(forwarded.as_bytes(), "forwarded.eml", use_ocr=False)
    assert "available text" in text
    assert details["ocr_required"] is True
    assert classify_analysis([(status, details)], [], [], [], ocr_enabled=False)[0] == "ANALYZED"

    config = SimpleNamespace(max_objects=20, max_expanded_bytes=100000, max_archive_depth=3,
                             ocr_backend="rapidocr")
    with (patch("app.ocr.recognize", return_value=("recognized GIF text", {"page": 1})) as recognize,
          patch("app.extraction.settings", return_value=config)):
        text, status, _ = extract(forwarded.as_bytes(), "forwarded.eml")
    recognize.assert_called_once()
    assert "recognized GIF text" in text
    assert status == "ANALYZED"


def test_nested_eml_respects_shared_container_depth():
    inner = EmailMessage()
    inner["Subject"] = "Inner"
    inner.set_content("inner body")
    outer = EmailMessage()
    outer["Subject"] = "Outer"
    outer.set_content("outer body")
    outer.add_attachment(inner, filename="inner.eml")
    limits = SimpleNamespace(max_objects=20, max_expanded_bytes=100000, max_archive_depth=1)
    with patch("app.extraction.settings", return_value=limits):
        text, status, details = extract(outer.as_bytes(), "outer.eml")
    assert text.strip() == "outer body"
    assert status == "PARTIAL"
    assert details["children"] == ["PARTIAL"]


def test_real_fork_broker_parallel_requests_and_ocr_relay():
    from app.analysis_broker import AnalysisBroker
    broker = AnalysisBroker()
    try:
        with patch.object(broker, "ocr", return_value={"text": "recognized", "status": "ANALYZED", "details": {}}):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(broker.analyze, [mail_payload("first"), mail_payload("second", False)]))
        assert [r["parsed"]["subject"] for r in results] == ["first", "second"]
        assert results[0]["attachments"][1]["text"] == "recognized"
        assert len(results[1]["attachments"]) == 1
        assert results[0]["attachments"][0]["id"] != results[1]["attachments"][0]["id"]
    finally:
        broker.close()


def test_filesystem_and_network_confinement():
    from app.analysis_isolation import confine
    from app.sandbox import restrict
    with tempfile.TemporaryDirectory() as own, tempfile.TemporaryDirectory() as sibling:
        secret = Path(sibling) / "marker"
        secret.write_text("private")
        pid = os.fork()
        if pid == 0:
            try:
                os.chdir(own)
                os.environ["TMPDIR"] = own
                tempfile.tempdir = own
                confine(own)
                restrict(scan=True, unified=True)
                Path(own, "allowed").write_text("ok")
                try:
                    secret.read_text()
                except PermissionError:
                    pass
                else:
                    os._exit(2)
                try:
                    socket.socket()
                except PermissionError:
                    pass
                else:
                    os._exit(3)
                os._exit(0)
            except BaseException:
                os._exit(4)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0


def test_xlsx_text_limit_is_explicit_and_shared_across_sheets():
    from app.check_diagnostics import extraction_check
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["abc", 1])
    book.create_sheet().append(["def"])
    data = io.BytesIO()
    book.save(data)
    for limit, expected, state in [(9, "abc 1\ndef", "ANALYZED"), (8, "abc 1\nde", "PARTIAL")]:
        with patch("app.extraction.XLSX_TEXT_LIMIT", limit):
            text, status, details = extract(data.getvalue(), "large.xlsx", use_ocr=False)
        assert (text, status) == (expected, state)
        assert details["native_text_ranges"] == [[0, len(text)]]
        if state == "PARTIAL":
            assert details["xlsx_text_limit"] == limit and details["error"]
            assert classify_analysis([(status, details)], [], [], [], ocr_enabled=False)[0] == "PARTIAL"
            assert extraction_check(status, details) == {"status": "incomplete", "reason_code": "document_limit"}

    for damaged in (False, True):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as nested:
            nested.writestr("limited.xlsx", data.getvalue())
            if damaged:
                nested.writestr("damaged.xlsx", b"invalid archive")
        with patch("app.extraction.XLSX_TEXT_LIMIT", 8), patch(
            "app.advanced_detectors.static_scan", return_value={"findings": [], "engines": {}}
        ):
            _, status, details = extract(archive.getvalue(), "nested.zip", use_ocr=False)
        assert extraction_check(status, details) == (
            {"status": "error", "reason_code": "parser_failure"} if damaged
            else {"status": "incomplete", "reason_code": "document_limit"}
        )


def test_dat_decodes_only_verified_text_within_extraction_budget():
    from app.config import settings

    text = "Проверка\r\nПример\t123"
    for encoding in ("utf-8", "utf-8-sig", "utf-16", "utf-32"):
        extracted, status, details = extract(text.encode(encoding), "payload.DAT", use_ocr=False)
        assert (extracted, status) == (text, "ANALYZED")
        assert details["native_text_ranges"] == [[0, len(text)]]

    for binary in (b"letters\x00tail", b"letters\x7ftail", b"letters\xfftail",
                   b"\xff\xfe\x00\x00x", text.encode("utf-16-le")):
        extracted, status, details = extract(binary, "payload.dat", mime="text/plain", use_ocr=False)
        assert (extracted, status) == ("", "UNSUPPORTED")
        assert details["reason_code"] == "unsupported_attachment_format"

    limits = settings()
    for budget in ([limits.max_objects, 0], [0, limits.max_expanded_bytes - 1]):
        extracted, status, details = extract(b"abc", "payload.dat", budget=budget, use_ocr=False)
        assert (extracted, status) == ("", "PARTIAL")
        assert details["error"] == "attachment_expansion_limit"
