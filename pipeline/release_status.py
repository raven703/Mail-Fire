"""Read the last host-verified release, without a Docker socket or new privileges."""
import json
from pathlib import Path
import re

from django.conf import settings

RECORD = Path("/mice-metrics/installed-release.json")


def release_status(record_path=None, revision_path=None, pending_path=None):
    record_path = Path(record_path or RECORD)
    revision_path = Path(revision_path or settings.BASE_DIR / ".mice-build-revision")
    try:
        actual = revision_path.read_text().strip()
    except OSError:
        actual = ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", actual):
        actual = ""
    result = {"runtime_revision": actual[:12], "state": "unknown"}
    pending_path = Path(pending_path or record_path.with_name("pending-release.json"))
    if pending_path.exists():
        result["pending"] = True
        try:
            if pending_path.stat().st_size <= 256 * 1024:
                value = json.loads(pending_path.read_text())["release"]
                if re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*", value):
                    result["pending_version"] = value
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        if record_path.stat().st_size > 256 * 1024:
            return result
        data = json.loads(record_path.read_text())
        version = data["release"]
        revision = data["revision"]
        if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*", version):
            return result
        if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
            return result
        images = data["images"]
        services = data["services"]
        expected = {"runtime", "nginx", "parser", "ocr", "surya", "semantic", "neural", "training"}
        if len(images) != len(expected) or {row["component"] for row in images} != expected:
            return result
        runtime = next(row for row in images if row["component"] == "runtime")
        components = []
        for image in images:
            rows = [row for row in services if row["component"] == image["component"]]
            status = ("match" if rows and all(row["status"] == "match" for row in rows)
                      else "mismatch" if rows else "disabled")
            components.append({"name": image["component"], "tag": image["tag"],
                               "status": status, "count": len(rows)})
        web_matches = bool(actual) and runtime["tag"] == "mice-runtime:" + actual[:12]
        result.update(version=version, revision=revision[:12],
                      verified_at=data.get("verified_at", ""), components=components,
                      state="verified" if not result.get("pending") and web_matches and all(
                          c["status"] != "mismatch" for c in components) else "mismatch")
    except (OSError, ValueError, KeyError, TypeError, StopIteration, AttributeError):
        return result
    return result
