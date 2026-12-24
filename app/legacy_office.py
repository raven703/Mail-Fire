"""Trusted broker client for legacy Office conversion; never called inside a sandbox."""
from pathlib import PurePosixPath
import os

import httpx

MODERN = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
LIMIT = 20 * 1024**2


def convert(data, name, timeout=20):
    suffix = PurePosixPath(name.lower()).suffix
    if suffix not in MODERN or not 0 < len(data) <= LIMIT:
        raise ValueError("legacy_office_limit")
    url = os.environ.get("MICE_CONVERTER_URL", "")
    if not url:
        raise ValueError("legacy_office_unavailable")
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        with client.stream("POST", url.rstrip("/") + "/convert",
                           params={"ext": suffix[1:], "target": "modern"}, content=data) as response:
            response.raise_for_status()
            output = bytearray()
            for chunk in response.iter_bytes():
                if len(output) + len(chunk) > LIMIT:
                    raise ValueError("legacy_office_limit")
                output.extend(chunk)
    if not output.startswith(b"PK"):
        raise ValueError("legacy_office_invalid")
    return bytes(output), name + MODERN[suffix]


def failure():
    return {"text": "", "status": "PARTIAL", "details": {
        "error": "legacy_office_conversion_failed", "native_text_ranges": [],
        "text_provenance_version": 1}}
