import io
import zipfile
from pathlib import PurePosixPath

from bs4 import BeautifulSoup

from app.config import settings


def _archive_members(archive, budget):
    for member in archive.infolist():
        path = PurePosixPath(member.filename)
        if (
            path.is_absolute()
            or ".." in path.parts
            or member.external_attr >> 16 & 0o170000 == 0o120000
        ):
            raise ValueError("Unsafe archive path")
        if member.is_dir():
            continue
        if member.flag_bits & 1:
            yield member.filename, "", None
            continue
        if (
            member.file_size > settings().max_expanded_bytes - budget[1]
            or member.file_size > max(member.compress_size, 1) * 200
        ):
            raise ValueError("Archive expansion limit")
        if budget[0] >= settings().max_objects:
            raise ValueError("Archive object limit")
        yield member.filename, "", archive.read(member)


def _shift_provenance(details, offset):
    """Translate parser-owned character offsets when concatenating children."""
    native = [[a + offset, b + offset] for a, b in details.get("native_text_ranges", [])]
    records = []
    for page in details.get("ocr", []):
        page = dict(page)
        if "text_start" in page and "text_end" in page:
            page["text_start"] += offset
            page["text_end"] += offset
        records.append(page)
    return native, records


def _extract_children(children, depth, budget, use_ocr, force_ocr):
    from app.advanced_detectors import static_scan

    texts, states, findings, ocr_records, native = [], [], [], [], []
    offset = 0
    ocr_required = incomplete = False
    for name, mime, data in children:
        if data is None:
            states.append("ENCRYPTED")
            incomplete = True
            continue
        text, state, details = extract(data, name, depth + 1, budget, mime=mime,
                                       use_ocr=use_ocr, force_ocr=force_ocr)
        if texts:
            offset += 1
        ranges, records = _shift_provenance(details, offset)
        native.extend(ranges)
        ocr_records.extend(records)
        texts.append(text)
        offset += len(text)
        states.append(state)
        findings.extend(static_scan(data, name)["findings"])
        findings.extend(details.get("findings", []))
        needs_ocr = state == "PARTIAL" and details.get("ocr_required") is True
        ocr_required |= needs_ocr
        incomplete |= state != "ANALYZED" and (not needs_ocr or bool(details.get("error")))
    details = {"children": states, "ocr": ocr_records, "findings": findings,
               "native_text_ranges": native}
    if not use_ocr:
        details["ocr_required"] = ocr_required
    if incomplete:
        details["error"] = "nested attachment extraction incomplete"
    return "\n".join(texts), "PARTIAL" if incomplete or ocr_required else "ANALYZED", details


def extract(data, name, depth=0, budget=None, *, mime="", use_ocr=True, force_ocr=False):
    text, status, details = _extract(data, name, depth, budget, mime=mime,
                                     use_ocr=use_ocr, force_ocr=force_ocr)
    if "native_text_ranges" not in details:
        # Simple native formats have no OCR. Never infer native provenance
        # from a successful image extraction or an unknown/failed parser.
        details["native_text_ranges"] = ([[0, len(text)]] if text and status == "ANALYZED"
                                          and not details.get("ocr") and not details.get("ocr_required") else [])
    details["text_provenance_version"] = 1
    return text, status, details


def _extract(data, name, depth=0, budget=None, *, mime="", use_ocr=True, force_ocr=False):
    budget = budget if budget is not None else [0, 0]
    budget[0] += 1
    budget[1] += len(data)
    if budget[0] > settings().max_objects or budget[1] > settings().max_expanded_bytes:
        raise ValueError("Лимит извлечения")
    suffix = PurePosixPath(name.lower()).suffix
    try:
        if suffix == ".eml" or mime == "message/rfc822":
            from app.mail import parse_mail

            if depth >= settings().max_archive_depth:
                return "", "PARTIAL", {"error": "mail depth"}
            mail = parse_mail(data)
            text, status, details = _extract_children(mail["attachments"], depth, budget, use_ocr, force_ocr)
            body = mail["text"]
            offset = len(body) + 1 if body and text else len(body)
            native, records = _shift_provenance(details, offset)
            details["native_text_ranges"] = ([[0, len(body)]] if body else []) + native
            details["ocr"] = records
            return "\n".join(filter(None, (body, text))), status, details
        if data.startswith(b"%PDF"):
            import pymupdf

            with pymupdf.open(stream=data, filetype="pdf") as doc:
                if doc.needs_pass:
                    return "", "ENCRYPTED", {}
                if len(doc) > 200:
                    return "", "PARTIAL", {"error": "page limit"}
                pages = []
                ocr_pages, native = [], []
                offset = 0
                failed = False
                for index, page in enumerate(doc):
                    text = page.get_text()
                    if index:
                        offset += 1
                    if (force_ocr or len(text.strip()) < 20) and use_ocr and settings().ocr_backend != "disabled":
                        from app.ocr import recognize
                        try:
                            if page.rect.width * page.rect.height * 4 > 25000000:
                                raise ValueError("Pixel limit")
                            recognized, metadata = recognize(
                                page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes("png"), index + 1
                            )
                        except Exception:
                            # Keep native text of this and other pages; the
                            # missing OCR remains a real extraction failure.
                            failed = True
                            if text:
                                native.append([offset, offset + len(text)])
                        else:
                            text = recognized
                            ocr_pages.append({**metadata, "text_start": offset, "text_end": offset + len(text)})
                    elif text:
                        native.append([offset, offset + len(text)])
                    pages.append(text)
                    offset += len(text)
                return (
                    "\n".join(pages),
                    "PARTIAL" if failed or any(len(t.strip()) < 20 and index + 1 not in
                                     {p["page"] for p in ocr_pages}
                                     for index, t in enumerate(pages)) else "ANALYZED",
                    {
                        "ocr_required": any(len(t.strip()) < 20 for t in pages),
                        "pages": len(pages),
                        "ocr": ocr_pages, "native_text_ranges": native,
                        **({"error": "OCR page extraction failed"} if failed else {}),
                    },
                )
        image_suffixes = {".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp", ".webp", ".gif"}
        if suffix in image_suffixes or data.startswith((b"GIF87a", b"GIF89a")):
            if not use_ocr or settings().ocr_backend == "disabled":
                return "", "PARTIAL", {"ocr_required": True}
            from app.ocr import recognize

            from PIL import Image
            texts, pages = [], []
            offset = 0
            with Image.open(io.BytesIO(data)) as image:
                if getattr(image, "n_frames", 1) > 200:
                    raise ValueError("Page limit")
                for index in range(getattr(image, "n_frames", 1)):
                    image.seek(index)
                    if image.width * image.height > 25000000:
                        raise ValueError("Pixel limit")
                    output = io.BytesIO()
                    image.convert("RGB").save(output, format="PNG")
                    text, details = recognize(output.getvalue(), index + 1)
                    if texts:
                        offset += 1
                    texts.append(text)
                    pages.append({**details, "text_start": offset, "text_end": offset + len(text)})
                    offset += len(text)
            text = "\n".join(texts)
            return text, "ANALYZED", {"pages": len(pages), "ocr": pages, "native_text_ranges": []}
        if suffix == ".docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            return (
                "\n".join(
                    [p.text for p in doc.paragraphs]
                    + [" ".join(c.text for c in r.cells) for t in doc.tables for r in t.rows]
                ),
                "ANALYZED",
                {},
            )
        if suffix == ".xlsx":
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
            try:
                return (
                    "\n".join(
                        " ".join(str(c) for c in row if c is not None)
                        for sheet in book
                        for row in sheet.values
                    ),
                    "ANALYZED",
                    {},
                )
            finally:
                book.close()
        if suffix == ".pptx":
            from pptx import Presentation

            return (
                "\n".join(
                    s.text
                    for slide in Presentation(io.BytesIO(data)).slides
                    for s in slide.shapes
                    if s.has_text_frame
                ),
                "ANALYZED",
                {},
            )
        if zipfile.is_zipfile(io.BytesIO(data)):
            if depth >= settings().max_archive_depth:
                return "", "PARTIAL", {"error": "archive depth"}
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return _extract_children(_archive_members(archive, budget), depth, budget, use_ocr, force_ocr)
        if suffix in {
            ".txt",
            ".csv",
            ".json",
            ".xml",
            ".html",
            ".htm",
            ".py",
            ".js",
            ".ts",
            ".sql",
            ".ps1",
            ".sh",
            ".c",
            ".cpp",
            ".h",
            ".java",
            ".go",
            ".cs",
        }:
            text = data.decode("utf-8", errors="replace")
            if suffix in {".html", ".htm"}:
                text = BeautifulSoup(text, "html.parser").get_text(" ")
            return text, "ANALYZED", {}
        return "", "UNSUPPORTED", {"reason": "Parser not installed or format unsupported"}
    except Exception as exc:
        return "", "FAILED", {"error": type(exc).__name__}
