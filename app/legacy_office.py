"""Trusted broker client for legacy Office conversion; never called inside a sandbox."""
from pathlib import PurePosixPath
import os

import httpx

MODERN = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
LIMIT = 20 * 1024**2
CONVERSION_SECONDS = 20


def convert(data, name, timeout=CONVERSION_SECONDS):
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
    if output.startswith(b"PK"):
        return bytes(output), name + MODERN[suffix]
    if output.startswith(b"%PDF-"):
        # Older offline converters return PDF even when asked for a modern
        # Office document. Use its rendered content with the regular PDF parser.
        return bytes(output), name + ".pdf"
    raise ValueError("legacy_office_invalid")


def failure():
    return {"text": "", "status": "PARTIAL", "details": {
        "error": "legacy_office_conversion_failed", "native_text_ranges": [],
        "text_provenance_version": 1}}


def serve_helper(channel):
    """Trusted relay for nested Office files; bounded to the existing budgets."""
    import base64
    from app.analysis_ipc import receive, send
    from app.config import settings

    try:
        for _ in range(settings().max_objects):
            frame = receive(channel)
            if frame.get("operation") != "legacy_office":
                return
            name = frame.get("name")
            if not isinstance(name, str) or len(name) > 1024:
                return
            data = base64.b64decode(frame["data"], validate=True)
            try:
                converted, modern = convert(data, name)
                result = {"data": base64.b64encode(converted).decode(), "name": modern}
            except (ValueError, httpx.HTTPError):
                result = {"error": "legacy_office_conversion_failed"}
            send(channel, result)
    except (OSError, EOFError, ValueError, KeyError):
        pass
    finally:
        channel.close()
