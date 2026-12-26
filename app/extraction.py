import codecs
import io
from subprocess import TimeoutExpired
import zipfile
from pathlib import PurePosixPath

from bs4 import BeautifulSoup

from app.check_diagnostics import EXTRACTION_LIMIT_ERRORS, SCOPE_REASONS
from app.config import settings
from app.ocr_formats import IMAGE_MIME_SUFFIX, IMAGE_SUFFIXES, ocr_filename as ocr_filename


class ArchiveLimit(ValueError):
    pass


def _dat_text(data):
    encoding = "utf-8-sig"
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        return None
    # Check the whole, already budgeted payload. Legacy 8-bit encodings and
    # BOM-less UTF-16 are deliberately ambiguous for this extension.
    if text.strip() and all(char.isprintable() or char in "\t\r\n" for char in text):
        return text
    return None


def _archive_members(archive, budget, include=None):
    for member in archive.infolist():
        path = PurePosixPath(member.filename)
        if (
            path.is_absolute()
            or ".." in path.parts
            or member.external_attr >> 16 & 0o170000 == 0o120000
        ):
            raise ValueError("Unsafe archive path")
        if member.is_dir() or (include is not None and not include(path)):
            continue
        if member.flag_bits & 1:
            yield member.filename, "", None
            continue
        if (
            member.file_size > settings().max_expanded_bytes - budget[1]
            or member.file_size > max(member.compress_size, 1) * 200
        ):
            raise ArchiveLimit(member.filename, "attachment_expansion_limit")
        if budget[0] >= settings().max_objects:
            raise ArchiveLimit(member.filename, "attachment_expansion_limit")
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


def _static_batches(children, *, office):
    """Amortize process startup across small raster or XML members."""
    from app.analysis_ipc import helper_gateway

    def flush(batch):
        if len(batch) > 1:
            frame = b"".join(len(data).to_bytes(4, "big") + data for _, _, data in batch)
            try:
                results = helper_gateway("secrets_batch", frame)["results"]
                if len(results) == len(batch):
                    yield from zip(batch, results)
                    return
            except (TimeoutError, KeyError, ValueError, TimeoutExpired):
                pass
        for child in batch:
            yield child, None

    batch, size = [], 0
    for child in children:
        data = child[2]
        xml = PurePosixPath(child[0]).suffix.lower() in {".xml", ".rels"}
        if helper_gateway is None or not (office or xml) or data is None or len(data) > 512 * 1024:
            yield from flush(batch)
            batch, size = [], 0
            yield child, None
            continue
        if len(batch) == 16 or size + len(data) + 4 > 2 * 1024**2:
            yield from flush(batch)
            batch, size = [], 0
        batch.append(child)
        size += len(data) + 4
    yield from flush(batch)


def _extract_children(children, depth, budget, use_ocr, force_ocr, page_work=None, *, office=False):
    texts, states, findings, ocr_records, native = [], [], [], [], []
    offset = 0
    ocr_required = incomplete = ocr_failed = native_page_limit = False
    child_errors = []

    def bounded_children():
        try:
            yield from children
        except ArchiveLimit as exc:
            name, code = exc.args
            child_errors.append({"name": name, "error": code})

    members = bounded_children()
    items = _static_batches(members, office=office) if page_work is None else ((item, None) for item in members)
    for (name, mime, data), secrets in items:
        if data is None:
            states.append("ENCRYPTED")
            child_errors.append({"name": name, "error": "encrypted_attachment"})
            incomplete = True
            continue
        text, state, details = extract(data, name, depth + 1, budget, mime=mime,
                                       use_ocr=use_ocr, force_ocr=force_ocr, page_work=page_work)
        if page_work is not None and page_work.target and len(page_work.documents) > page_work.target[0]:
            break
        if texts:
            offset += 1
        ranges, records = _shift_provenance(details, offset)
        native.extend(ranges)
        ocr_records.extend(records)
        texts.append(text)
        offset += len(text)
        states.append(state)
        if page_work is None:
            from app.advanced_detectors import static_scan

            try:
                if secrets is not None:
                    findings.extend(secrets["findings"])
                    findings.extend(static_scan(data, name, engines={"static_files": True, "secrets": False})["findings"])
                else:
                    scanned = static_scan(data, name, extracted_text=text)
                    findings.extend(scanned["findings"])
                    if any(state not in {"OK", "DISABLED"} for state in scanned["engines"].values()):
                        child_errors.append({"name": name, "error": "static_scan_failed"})
            except Exception:
                # A damaged child must not erase text/evidence from its siblings
                # or a successful conversion of this same child.
                incomplete = True
                child_errors.append({"name": name, "error": "static_scan_failed"})
        findings.extend(details.get("findings", []))
        needs_ocr = state == "PARTIAL" and details.get("ocr_required") is True
        ocr_required |= needs_ocr
        ocr_failed |= details.get("ocr_failed") is True
        native_page_limit |= details.get("native_page_limit") is True
        incomplete |= state != "ANALYZED" and (not needs_ocr or bool(details.get("error")))
        if details.get("error"):
            child_errors.append({"name": name, "error": details["error"],
                                 **({"reason_code": details["reason_code"]} if details.get("reason_code") else {})})
        elif state in {"UNSUPPORTED", "ENCRYPTED"}:
            child_errors.append({"name": name, "error": "unsupported_nested_format" if state == "UNSUPPORTED"
                                 else "encrypted_attachment"})
    details = {"children": states, "ocr": ocr_records, "findings": findings,
               "native_text_ranges": native}
    details["ocr_required"] = ocr_required
    if ocr_failed:
        details["ocr_failed"] = True
    if native_page_limit:
        details["native_page_limit"] = True
    if incomplete or child_errors:
        details["error"] = "nested attachment extraction incomplete"
        details["child_errors"] = child_errors
        reasons = {child.get("reason_code") or EXTRACTION_LIMIT_ERRORS.get(child["error"], child["error"])
                   for child in child_errors}
        if reasons and reasons <= SCOPE_REASONS:
            details["reason_code"] = min(reasons, key=lambda code: (code != "attachment_expansion_limit", code))
    return "\n".join(texts), "PARTIAL" if incomplete or child_errors or ocr_required else "ANALYZED", details


def _office_media(data, text, prefix, depth, budget, use_ocr, force_ocr, page_work=None):
    """Native Office text plus only embedded supported raster images."""
    native = [[0, len(text)]] if text else []

    def media(path):
        return path.parts[:2] == (prefix, "media") and path.suffix.lower() in IMAGE_SUFFIXES

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if not any(media(PurePosixPath(m.filename)) for m in archive.infolist() if not m.is_dir()):
                return text, "ANALYZED", {"native_text_ranges": native}
            if depth >= settings().max_archive_depth:
                return text, "PARTIAL", {"native_text_ranges": native, "error": "office media depth"}
            child, status, details = _extract_children(_archive_members(archive, budget, media),
                                                       depth, budget, use_ocr, force_ocr, page_work, office=True)
        offset = len(text) + 1 if text and child else len(text)
        ranges, records = _shift_provenance(details, offset)
        details["native_text_ranges"] = native + ranges
        details["ocr"] = records
        return "\n".join(filter(None, (text, child))), status, details
    except Exception as exc:
        return text, "PARTIAL", {"native_text_ranges": native, "error": type(exc).__name__}


# Worksheet XML can expand into millions of tokens in the rule engine.
XLSX_TEXT_LIMIT = 100_000


def _worksheet_notes(data):
    """Read optional notes omitted by openpyxl read-only mode, inside the sandbox."""
    from lxml import etree

    notes = []
    remaining = 8192
    xml_budget = 2 * 1024**2
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            if not member.filename.startswith(("xl/comments", "xl/threadedComments/")) or not member.filename.endswith(".xml"):
                continue
            if member.file_size > xml_budget or member.file_size > max(1, member.compress_size) * 200:
                break
            xml_budget -= member.file_size
            parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
            root = etree.fromstring(archive.read(member), parser)
            for note in root.iter("{*}comment", "{*}threadedComment"):
                text = "".join(note.itertext()).strip()[:remaining]
                if text:
                    notes.append(text)
                    remaining -= len(text)
                if not remaining:
                    return notes
    return notes


def _worksheet_text(book, layout):
    lines = []
    remaining = XLSX_TEXT_LIMIT
    for sheet in book:
        for row in sheet.values:
            values = [str(c) for c in row if c is not None]
            line = " ".join(values)
            layout.append(list(map(len, values)))
            remaining -= bool(lines)
            if len(line) > remaining:
                if remaining > 0:
                    lines.append(line[:remaining])
                return "\n".join(lines), True
            lines.append(line)
            remaining -= len(line)
    return "\n".join(lines), False


def _pdf_ocr_regions(page, native, force):
    """Select rendered content, not a length threshold on native text."""
    import pymupdf
    if force:
        return [page.rect]
    images = page.get_image_info()
    if not native.strip():
        return [page.rect] if images or page.get_bboxlog() or page.first_annot or page.first_widget else []
    regions = []
    for image in images:
        rect = (pymupdf.Rect(image["bbox"]) * page.rotation_matrix) & page.rect
        if not rect.is_empty and not rect.is_infinite and rect not in regions:
            regions.append(rect)
    return regions


def extract(data, name, depth=0, budget=None, *, mime="", use_ocr=True, force_ocr=False, page_work=None,
            precharged=False):
    text, status, details = _extract(data, name, depth, budget, mime=mime,
                                     use_ocr=use_ocr, force_ocr=force_ocr, page_work=page_work,
                                     precharged=precharged)
    if "native_text_ranges" not in details:
        # Simple native formats have no OCR. Never infer native provenance
        # from a successful image extraction or an unknown/failed parser.
        details["native_text_ranges"] = ([[0, len(text)]] if text and status == "ANALYZED"
                                          and not details.get("ocr") and not details.get("ocr_required") else [])
    details["text_provenance_version"] = 1
    return text, status, details


def _extract(data, name, depth=0, budget=None, *, mime="", use_ocr=True, force_ocr=False, page_work=None,
             precharged=False):
    budget = budget if budget is not None else [0, 0]
    if not precharged:
        if budget[0] >= settings().max_objects or len(data) > settings().max_expanded_bytes - budget[1]:
            return "", "PARTIAL", {"error": "attachment_expansion_limit"}
        budget[0] += 1
        budget[1] += len(data)
    suffix = PurePosixPath(name.lower()).suffix
    try:
        if suffix == ".eml" or mime == "message/rfc822":
            from app.mail import parse_mail

            if depth >= settings().max_archive_depth:
                return "", "PARTIAL", {"error": "mail depth"}
            mail = parse_mail(data)
            text, status, details = _extract_children(mail["attachments"], depth, budget, use_ocr, force_ocr, page_work)
            body = mail["text"]
            offset = len(body) + 1 if body and text else len(body)
            native, records = _shift_provenance(details, offset)
            details["native_text_ranges"] = ([[0, len(body)]] if body else []) + native
            details["ocr"] = records
            return "\n".join(filter(None, (body, text))), status, details
        if data.startswith(b"%PDF"):
            if page_work is not None:
                return page_work.visit(data, name, pdf=True)
            import pymupdf

            with pymupdf.open(stream=data, filetype="pdf") as doc:
                if doc.needs_pass:
                    return "", "ENCRYPTED", {}
                if len(doc) > 200:
                    return "", "PARTIAL", {"ocr_required": True, "native_page_limit": True,
                                           **({"error": "page limit"} if use_ocr else {})}
                parts, ocr_pages, native = [], [], []
                offset = 0
                failed = required = False
                region_count = 0
                for index, page in enumerate(doc):
                    text = page.get_text()
                    if text:
                        if parts:
                            offset += 1
                        native.append([offset, offset + len(text)])
                        parts.append(text)
                        offset += len(text)
                    regions = _pdf_ocr_regions(page, text, force_ocr)
                    if regions and (not use_ocr or settings().ocr_backend == "disabled"):
                        required = True
                        continue
                    for region in regions:
                        from app.ocr import recognize
                        region_count += 1
                        if region_count > 200:
                            failed = required = True
                            break
                        try:
                            if region.width * region.height * 4 > 25000000:
                                raise ValueError("Pixel limit")
                            recognized, metadata = recognize(
                                page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=region).tobytes("png"), index + 1
                            )
                        except Exception:
                            failed = required = True
                            continue
                        if parts:
                            offset += 1
                        ocr_pages.append({**metadata, "text_start": offset, "text_end": offset + len(recognized)})
                        parts.append(recognized)
                        offset += len(recognized)
                return (
                    "\n".join(parts), "PARTIAL" if required else "ANALYZED",
                    {"ocr_required": required, "pages": len(doc), "ocr": ocr_pages,
                     "native_text_ranges": native,
                     **({"error": "OCR page extraction failed", "ocr_failed": True} if failed else {})},
                )
        if (suffix in IMAGE_SUFFIXES or mime in IMAGE_MIME_SUFFIX or
                data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
                                 b"II*\x00", b"MM\x00*")) or
                data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            if page_work is not None:
                return page_work.visit(data, name, pdf=False)
            if not use_ocr or settings().ocr_backend == "disabled":
                # Only inspect tiny candidates here, inside the existing sandbox.
                if len(data) <= 4096 and data.startswith((b"GIF87a", b"GIF89a", b"\x89PNG")):
                    from PIL import Image
                    with Image.open(io.BytesIO(data)) as pixel:
                        if pixel.size == (1, 1) and getattr(pixel, "n_frames", 1) == 1:
                            pixel.load()
                            return "", "ANALYZED", {"ocr_required": False, "technical_pixel": True}
                return "", "PARTIAL", {"ocr_required": True}
            from app.ocr import recognize

            from PIL import Image
            texts, pages = [], []
            offset = 0
            failed = False
            with Image.open(io.BytesIO(data)) as image:
                if getattr(image, "n_frames", 1) > 200:
                    raise ValueError("Page limit")
                for index in range(getattr(image, "n_frames", 1)):
                    image.seek(index)
                    if image.width * image.height > 25000000:
                        raise ValueError("Pixel limit")
                    output = io.BytesIO()
                    image.convert("RGB").save(output, format="PNG")
                    try:
                        text, details = recognize(output.getvalue(), index + 1)
                    except Exception:
                        failed = True
                        continue
                    if texts:
                        offset += 1
                    texts.append(text)
                    pages.append({**details, "text_start": offset, "text_end": offset + len(text)})
                    offset += len(text)
            text = "\n".join(texts)
            return text, ("PARTIAL" if pages else "FAILED") if failed else "ANALYZED", {
                "pages": len(pages), "ocr": pages, "native_text_ranges": [],
                **({"ocr_failed": True, "ocr_required": True, "error": "OCR image extraction failed"} if failed else {}),
            }
        if suffix in {".doc", ".xls", ".ppt"}:
            from app.analysis_ipc import helper_gateway
            if helper_gateway is None:
                return "", "PARTIAL", {"error": "legacy_office_conversion_required"}
            try:
                result = helper_gateway("legacy_office", data, name)
                if "data" not in result:
                    return "", "PARTIAL", {"error": "legacy_office_conversion_failed"}
                converted = __import__("base64").b64decode(result["data"], validate=True)
                # The converter returns another representation of the same
                # object. Charge its bytes without using a second object slot.
                if len(converted) > settings().max_expanded_bytes - budget[1]:
                    return "", "PARTIAL", {"reason_code": "attachment_expansion_limit",
                                           "error": "attachment_expansion_limit"}
                budget[1] += len(converted)
                text, status, details = _extract(converted, result["name"], depth, budget,
                    use_ocr=use_ocr, force_ocr=force_ocr, page_work=page_work, precharged=True)
                details["legacy_office_converted"] = True
                if result["name"].endswith(".pdf"):
                    details["legacy_office_pdf_fallback"] = True
                return text, status, details
            except Exception:
                return "", "PARTIAL", {"error": "legacy_office_conversion_failed"}
        if suffix == ".docx":
            if page_work is not None:
                return _office_media(data, "", "word", depth, budget, False, False, page_work)
            from docx import Document

            doc = Document(io.BytesIO(data))
            text = "\n".join([p.text for p in doc.paragraphs]
                             + [" ".join(c.text for c in r.cells) for t in doc.tables for r in t.rows])
            return _office_media(data, text, "word", depth, budget, use_ocr, force_ocr, page_work)
        if suffix == ".xlsx":
            if page_work is not None:
                return _office_media(data, "", "xl", depth, budget, False, False, page_work)
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
            try:
                layout = []
                sheets = book.sheetnames
                text, truncated = _worksheet_text(book, layout)
            finally:
                book.close()
            text, status, details = _office_media(data, text, "xl", depth, budget, use_ocr, force_ocr, page_work)
            details.update(table_layout=layout, table_sheets=sheets)
            try:
                notes = _worksheet_notes(data)
                if notes:
                    details["table_notes"] = notes
            except (ValueError, SyntaxError, OSError, RuntimeError, zipfile.BadZipFile):
                details["table_notes_unavailable"] = True
            if truncated:
                if not details.get("error"):
                    details.update(error="Превышен лимит текста XLSX", reason_code="document_limit")
                details["xlsx_text_limit"] = XLSX_TEXT_LIMIT
                status = "PARTIAL"
            return text, status, details
        if suffix == ".pptx":
            if page_work is not None:
                return _office_media(data, "", "ppt", depth, budget, False, False, page_work)
            from pptx import Presentation

            text = "\n".join(s.text for slide in Presentation(io.BytesIO(data)).slides
                             for s in slide.shapes if s.has_text_frame)
            return _office_media(data, text, "ppt", depth, budget, use_ocr, force_ocr, page_work)
        if zipfile.is_zipfile(io.BytesIO(data)):
            if depth >= settings().max_archive_depth:
                return "", "PARTIAL", {"error": "archive depth"}
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return _extract_children(_archive_members(archive, budget), depth, budget, use_ocr, force_ocr, page_work)
        if page_work is not None:
            return "", "ANALYZED", {}
        if suffix == ".dat":
            text = _dat_text(data)
            if text is not None:
                return text, "ANALYZED", {}
        if suffix in {
            ".txt",
            ".csv",
            ".json",
            ".xml",
            ".rels",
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
        return "", "UNSUPPORTED", {"reason_code": "unsupported_attachment_format",
                                   "reason": "Parser not installed or format unsupported"}
    except Exception as exc:
        return "", "FAILED", {"error": type(exc).__name__}
