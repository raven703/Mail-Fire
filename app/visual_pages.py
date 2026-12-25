"""Passive image preparation inside the isolated parser, never in the web worker."""
import base64
import io
import json
from pathlib import PurePosixPath

MAX_PAGES = 32
MAX_PIXELS = 25_000_000
MAX_OUTPUT = 12 * 1024**2
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif"}
OFFICE_SUFFIXES = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}


def supported(name, mime=""):
    suffix = PurePosixPath(name.lower()).suffix
    return suffix in IMAGE_SUFFIXES | OFFICE_SUFFIXES | {".pdf", ".zip", ".eml", ".msg", ".doc", ".xls", ".ppt", ".rar", ".7z"} or mime.startswith("image/") or mime in {"application/pdf", "message/rfc822"}


def render(data, options):
    from PIL import Image, ImageOps
    from app.config import settings
    import zipfile
    import pymupdf

    options = json.loads(options)
    start = int(options.get("start", 0))
    count = int(options.get("count", MAX_PAGES))
    crop = options.get("crop")
    if not 0 <= start < 200 or not 1 <= count <= MAX_PAGES:
        raise ValueError("Invalid visual page range")
    if crop is not None and (not isinstance(crop, list) or len(crop) != 4 or
            any(type(x) not in (int, float) or not 0 <= x <= 1 for x in crop) or
            crop[0] >= crop[2] or crop[1] >= crop[3]):
        raise ValueError("Invalid crop")
    result, errors, skipped, budget = [], [], [], [0, 0]
    seen, size = 0, 0
    more = False

    def emit(image, label, page):
        nonlocal seen, size, more
        seen += 1
        if seen <= start:
            return True
        if len(result) >= count:
            more = True
            return False
        if image.width * image.height > MAX_PIXELS:
            errors.append("pixel_limit")
            return True
        image = ImageOps.exif_transpose(image).convert("RGB")
        if min(image.size) < 16:
            skipped.append({"index": seen - 1, "reason": "image_too_small"})
            return True
        if crop is not None:
            w, h = image.size
            image = image.crop(tuple(round(v * (w if i % 2 == 0 else h)) for i, v in enumerate(crop)))
            if min(image.size) < 16:
                errors.append("crop_too_small")
                return True
        image.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "JPEG", quality=90)
        raw = out.getvalue()
        if size + len(raw) > MAX_OUTPUT:
            more = True
            return False
        size += len(raw)
        result.append({"index": seen - 1, "page": page, "part": label[:512],
                       "width": image.width, "height": image.height,
                       "image": base64.b64encode(raw).decode()})
        return True

    def walk(raw, name, depth=0, mime=""):
        budget[0] += 1
        budget[1] += len(raw)
        limits = settings()
        if depth > limits.max_archive_depth or budget[0] > limits.max_objects or budget[1] > limits.max_expanded_bytes:
            errors.append("object_limit")
            return True
        suffix = PurePosixPath(name.lower()).suffix
        try:
            if raw.startswith(b"%PDF"):
                with pymupdf.open(stream=raw, filetype="pdf") as doc:
                    if doc.needs_pass:
                        errors.append("encrypted")
                        return True
                    if len(doc) > 200:
                        errors.append("page_limit")
                    for i in range(min(len(doc), 200)):
                        # Skip already visited pages before rendering.
                        if seen < start:
                            skip()
                            continue
                        page = doc[i]
                        scale = min(2., 1800 / max(page.rect.width, page.rect.height))
                        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                        with Image.open(io.BytesIO(pix.tobytes("png"))) as image:
                            if not emit(image, name, i+1):
                                return False
                return True
            if suffix in IMAGE_SUFFIXES or raw.startswith((b"\x89PNG", b"\xff\xd8", b"GIF8", b"II*\x00", b"MM\x00*", b"BM")) or raw[:4]==b"RIFF" and raw[8:12]==b"WEBP":
                with Image.open(io.BytesIO(raw)) as image:
                    frames = getattr(image, "n_frames", 1)
                    if frames > 200:
                        errors.append("page_limit")
                    for i in range(min(frames, 200)):
                        image.seek(i)
                        if not emit(image, name, i+1):
                            return False
                return True
            if suffix in {".eml", ".msg"}:
                from app.mail import parse_mail
                for child, mime, value in parse_mail(raw)["attachments"]:
                    if supported(child, mime) and not walk(value, name + "/" + child, depth+1, mime):
                        return False
                return True
            if zipfile.is_zipfile(io.BytesIO(raw)):
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    for member in archive.infolist():
                        child = member.filename
                        path = PurePosixPath(child)
                        if path.is_absolute() or ".." in path.parts or member.external_attr >> 16 & 0o170000 == 0o120000:
                            errors.append("unsafe_archive_path")
                            continue
                        if member.is_dir() or (suffix in OFFICE_SUFFIXES and not ("/media/" in child or child.startswith("Pictures/"))) or not supported(child):
                            continue
                        if member.flag_bits & 1:
                            errors.append("encrypted")
                            continue
                        if budget[0] >= limits.max_objects or member.file_size > limits.max_expanded_bytes-budget[1] or member.file_size > max(1,member.compress_size)*200:
                            errors.append("archive_limit")
                            break
                        if not walk(archive.read(member), name + "/" + child, depth+1):
                            return False
                return True
            if supported(name, mime):
                errors.append("unsupported_visual")
        except Exception as exc:
            errors.append("invalid_image_or_document:" + type(exc).__name__)
        return True

    def skip():
        nonlocal seen
        seen += 1

    walk(data, str(options.get("name", "document"))[:512], mime=str(options.get("mime", ""))[:100])
    return {"pages": result, "errors": sorted(set(errors)), "skipped": skipped, "next": seen - 1 if more else None}
