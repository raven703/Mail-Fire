from app.advanced_detectors import pii, snils_valid, static_scan


def test_real_presidio_russian_recognizers():
    assert snils_valid("112-233-445 95")
    assert not snils_valid("112-233-445 96")
    from app.detectors import detect
    text = "ИНН 7707083893; СНИЛС 112-233-445 95; паспорт 45 01 123456"
    findings = pii(text) + detect(text)
    assert {"INN", "RU_SNILS", "RU_PASSPORT"} <= {r["category"] for r in findings}
    assert not any(r["category"] == "RU_SNILS" for r in pii("112-233-445 96"))


def test_real_yara_script_and_clean_text():
    assert static_scan(b"powershell -EncodedCommand QUJDRA==", "test.ps1")["findings"]
    assert not static_scan(b"Annual financial meeting agenda", "clean.txt")["findings"]


def test_real_detect_secrets():
    from app.secret_scan import scan
    assert scan(b'api_key = "synthetic-AbC123456789XYZabcdefgh987654321"')["findings"]
    assert not scan(b"No credentials in this meeting agenda")["findings"]


def test_office_secrets_use_extracted_text_and_container_strings():
    from unittest.mock import patch
    data = b"PK\x03\x04" + b"\xff" * 100 + b"visible-container-string"
    with patch("app.secret_scan.scan", return_value={"status": "OK", "findings": []}) as scan, \
            patch("app.advanced_detectors.yara_rules") as rules:
        static_scan(data, "large.XLSX", extracted_text="sheet text")
        scan.assert_called_once_with(b"sheet text\nvisible-container-string")
        rules.return_value.match.assert_called_once_with(data=data, timeout=10)


def test_pdf_secrets_use_readable_text_and_keep_other_static_findings():
    from subprocess import TimeoutExpired
    from unittest.mock import patch

    data = b"%PDF-1.7\n" + b"\xff\x00" * 10000 + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"
    with patch("app.secret_scan.scan", side_effect=TimeoutExpired("secrets", 35)) as scan:
        result = static_scan(data, "scan.pdf", extracted_text="PDF text")
        scan.assert_called_once_with(b"PDF text\n%PDF-1.7\nEICAR-STANDARD-ANTIVIRUS-TEST-FILE")
    assert result["engines"]["detect-secrets"] == "TimeoutExpired"
    assert any(hit["category"] == "YARA" for hit in result["findings"])
