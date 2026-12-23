"""File and MIME routing shared by the coordinator and isolated extractors."""
from pathlib import PurePosixPath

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
