import io
import zipfile
from pathlib import PurePosixPath

from bs4 import BeautifulSoup

from app.config import settings


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp", ".webp", ".gif"}
IMAGE_MIME_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
                     "image/tiff": ".tiff", "image/bmp": ".bmp", "image/x-ms-bmp": ".bmp",
                     "image/webp": ".webp"}


def ocr_filename(name, mime):
    """Preserve routing of unnamed MIME attachments across the OCR broker."""
    suffix = PurePosixPath(name.lower()).suffix
    if mime == "message/rfc822" and suffix != ".eml":
        return name + ".eml"
    if mime in IMAGE_MIME_SUFFIX and suffix not in IMAGE_SUFFIXES:
        return name + IMAGE_MIME_SUFFIX[mime]
    return name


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
    ocr_required = incomplete = ocr_failed = False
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
        ocr_failed |= details.get("ocr_failed") is True
        incomplete |= state != "ANALYZED" and (not needs_ocr or bool(details.get("error")))
    details = {"children": states, "ocr": ocr_records, "findings": findings,
               "native_text_ranges": native}
    details["ocr_required"] = ocr_required
    if ocr_failed:
        details["ocr_failed"] = True
    if incomplete:
        details["error"] = "nested attachment extraction incomplete"
    return "\n".join(texts), "PARTIAL" if incomplete or ocr_required else "ANALYZED", details


def _office_media(data, text, prefix, depth, budget, use_ocr, force_ocr):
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
                                                       depth, budget, use_ocr, force_ocr)
        offset = len(text) + 1 if text and child else len(text)
        ranges, records = _shift_provenance(details, offset)
        details["native_text_ranges"] = native + ranges
        details["ocr"] = records
        return "\n".join(filter(None, (text, child))), status, details
    except Exception as exc:
        return text, "PARTIAL", {"native_text_ranges": native, "error": type(exc).__name__}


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
            if not use_ocr or settings().ocr_backend == "disabled":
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
        if suffix == ".docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            text = "\n".join([p.text for p in doc.paragraphs]
                             + [" ".join(c.text for c in r.cells) for t in doc.tables for r in t.rows])
            return _office_media(data, text, "word", depth, budget, use_ocr, force_ocr)
        if suffix == ".xlsx":
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
            try:
                text = "\n".join(" ".join(str(c) for c in row if c is not None)
                                 for sheet in book for row in sheet.values)
            finally:
                book.close()
            return _office_media(data, text, "xl", depth, budget, use_ocr, force_ocr)
        if suffix == ".pptx":
            from pptx import Presentation

            text = "\n".join(s.text for slide in Presentation(io.BytesIO(data)).slides
                             for s in slide.shapes if s.has_text_frame)
            return _office_media(data, text, "ppt", depth, budget, use_ocr, force_ocr)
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
