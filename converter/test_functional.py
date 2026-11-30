"""Offline converter smoke tests; run inside a disposable hardened container.

Uses LibreOffice to generate six synthetic Office inputs from flat ODF sources.
These generated fixtures are smoke tests, not an independent compatibility corpus.
The broker must already be running on localhost:8091.
"""

import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


def request(path, data=None):
    with urllib.request.urlopen(
        "http://127.0.0.1:8091" + path, data=data, timeout=75,
    ) as response:
        return response.status, response.read(), response.headers.get_content_type()


def main():
    assert os.getuid() == 10001
    status = Path("/proc/self/status").read_text()
    assert "CapEff:\t0000000000000000" in status
    assert "NoNewPrivs:\t1" in status
    try:
        Path("/service/should-not-be-writable").write_text("test")
    except OSError:
        pass
    else:
        raise AssertionError("Root filesystem is writable")
    assert request("/health")[0] == 200
    namespaces = (
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0" '
        'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
    )
    marker = "MICE converter regression 123 / Проверка конвертации"
    cases = [
        ("fodt", "text", f"<office:text><text:p>{marker}</text:p></office:text>",
         ("doc:MS Word 97", "docx:Office Open XML Text")),
        ("fods", "spreadsheet", '<office:spreadsheet><table:table table:name="Test">'
         '<table:table-row><table:table-cell office:value-type="string">'
         f'<text:p>{marker}</text:p></table:table-cell></table:table-row>'
         '</table:table></office:spreadsheet>',
         ("xls:MS Excel 97", "xlsx:Calc MS Excel 2007 XML")),
        ("fodp", "presentation", '<office:presentation><draw:page draw:name="Test">'
         '<draw:frame svg:x="1cm" svg:y="1cm" svg:width="20cm" svg:height="5cm">'
         f'<draw:text-box><text:p>{marker}</text:p></draw:text-box></draw:frame>'
         '</draw:page></office:presentation>',
         ("ppt:MS PowerPoint 97", "pptx:Impress MS PowerPoint 2007 XML")),
    ]
    results = []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for suffix, kind, body, filters in cases:
            source = root / ("fixture." + suffix)
            source.write_text(
                f'<?xml version="1.0" encoding="UTF-8"?><office:document {namespaces} '
                f'office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.{kind}">'
                f'<office:body>{body}</office:body></office:document>',
                encoding="utf-8",
            )
            for export_filter in filters:
                extension = export_filter.split(":", 1)[0]
                subprocess.run([
                    "libreoffice", "-env:UserInstallation=" + (root / "generator").as_uri(),
                    "--headless", "--nologo", "--nodefault", "--norestore",
                    "--convert-to", export_filter, "--outdir", directory, str(source),
                ], check=True, timeout=60, env={"HOME": directory, "PATH": os.defpath})
                fixture = root / ("fixture." + extension)
                code, pdf, content_type = request("/convert?ext=" + extension, fixture.read_bytes())
                assert code == 200 and content_type == "application/pdf"
                assert pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-1024:]
                results.append({"format": extension, "input_bytes": fixture.stat().st_size,
                                "pdf_bytes": len(pdf), "status": "passed"})
        for extension in ("doc", "docx", "xls", "xlsx", "ppt", "pptx", "exe"):
            try:
                request("/convert?ext=" + extension, b"not an Office document")
            except urllib.error.HTTPError as error:
                assert error.code == 422
            else:
                raise AssertionError("Invalid input accepted: " + extension)
    print(json.dumps({"conversions": results, "invalid_inputs_rejected": 7,
                      "nonroot": True, "zero_capabilities": True,
                      "no_new_privileges": True, "readonly_root": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()