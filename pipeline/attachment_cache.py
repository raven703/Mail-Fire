"""Use the same signed cache for isolated native and static attachment processing."""
import hashlib
import json
import os
from contextlib import ExitStack
from pathlib import PurePosixPath

from app.attachment_results import reusable_native, identity as attachment_identity, valid_cost
from pipeline.parser_errors import ParserError
from records import result_cache

WIRE_BUDGET = 2 * 1024**2


def native_revision():
    return os.getenv("MICE_NATIVE_CACHE_REVISION")


def file_route(name, mime):
    return [PurePosixPath(name.lower()).suffix, mime]


def analyze(original, payload, validate, limits, call):
    """Get routing metadata in the sandbox before filling per-blob cache entries."""
    revision = native_revision()
    manifest = None
    if len(original) < 48 * 1024**2 and result_cache.key("unified-v1", revision, []):
        try:
            preflight = call("attachment_manifest", original)
            manifest = preflight["attachments"]
            depth = preflight.get("max_archive_depth")
        except (ParserError, ValueError, KeyError):
            # A rolling upgrade, Redis bypass or optional preflight rejection
            # must leave the established isolated analysis path available.
            pass
    if not manifest or len(manifest) > limits[0]:
        result = call("analyze_message", json.dumps(payload).encode())
        parsed, rows, evidence = validate(result)
        for _row in rows:
            result_cache.record("text", eligible=False, hit=False, called=True)
            if static_enabled(payload):
                result_cache.record("static", eligible=False, hit=False, called=True)
        return result, parsed, rows, evidence

    engines = payload["configuration"]["settings"].get("detectors", {})
    flags = [engines.get(name, True) for name in ("static_files", "secrets")]
    keys = [result_cache.key("unified-v1", revision, [identity, limits, depth, flags]) for identity in manifest]

    def ready(key):
        value = result_cache.get(key)
        native = value.get("native") if value else None
        if native is None:
            return None
        if not any(flags):
            return value
        scanned = value.get("static")
        if scanned and scanned["text_sha"] == hashlib.sha256(native["text"].encode()).hexdigest():
            return value
        return None
    with ExitStack() as stack:
        # A mail can contain several shared attachments. Global ordering is
        # required when concurrent workers acquire overlapping sets of keys.
        entries = {}
        for key in sorted(set(keys)):
            previous, owned = stack.enter_context(result_cache.fill(key, lookup=lambda key=key: ready(key)))
            entries[key] = (result_cache.get(key) if owned and previous is None else previous, owned)
        previous_bytes = 0
        requests = []
        for identity, key in zip(manifest, keys, strict=True):
            previous, owned = entries[key]
            previous = previous or {}
            size = len(json.dumps(previous))
            if previous_bytes + size > WIRE_BUDGET:
                previous = {}
                owned = False
            previous_bytes += size
            requests.append({"identity": identity, "store": owned, **previous})
        result = call("analyze_message", json.dumps({**payload, "attachment_cache": requests}).encode())
        parsed, rows, evidence = validate(result)
        accounting = result.pop("attachment_cache", [])
        if len(accounting) != len(rows) or len(rows) != len(keys):
            return result, parsed, rows, evidence
        for key, request, row, usage in zip(keys, requests, rows, accounting, strict=True):
            if attachment_identity(row["name"], row["mime"], row["raw"]) != request["identity"]:
                continue
            native_hit = bool(usage["native_hit"])
            result_cache.record("text", eligible=True, hit=native_hit, called=not native_hit)
            if "static_hit" in usage:
                static_hit = bool(usage["static_hit"])
                result_cache.record("static", eligible=True, hit=static_hit, called=not static_hit)
            if request["store"]:
                previous = {field: request[field] for field in ("native", "static") if field in request}
                value = dict(previous)
                cost = usage.get("native_cost")
                if valid_cost(cost) and reusable_native(row["status"], row["details"]):
                    value["native"] = {"cost": cost, "text": row["text"], "status": row["status"],
                                       "details": row["details"]}
                if "static" in usage:
                    value["static"] = usage["static"]
                if value != previous:
                    result_cache.put(key, value)
    return result, parsed, rows, evidence


def static_enabled(payload):
    engines = payload["configuration"]["settings"].get("detectors", {})
    return engines.get("static_files", True) or engines.get("secrets", True)
