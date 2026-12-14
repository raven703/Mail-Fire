"""Durable ZIP intake; expansion runs only inside the secret-free parser sandbox."""

import base64
import hashlib
from pathlib import PurePosixPath

from django.conf import settings
from django.db import transaction

from pipeline.ingestion import accept
from pipeline.rejections import ZIP_PREFIX, record_rejection
from app.uploads import ARCHIVE_ERRORS, MEMBER_ERRORS
from pipeline.parser_client import call
from pipeline.services import enqueue, finish, locked_current
from records.models import Blob


@transaction.atomic
def accept_bundle(data, source_key, name):
    if not 0 < len(data) <= settings.MICE_MAX_MESSAGE_BYTES:
        raise ValueError("Invalid upload size")
    digest = hashlib.sha256(data).hexdigest()
    Blob.objects.get_or_create(sha=digest, defaults={"data": data, "size": len(data)})
    return enqueue(
        "ingestion.bundle",
        {"blob_sha": digest, "source_key": source_key, "name": name[:1024]},
        "bundle:" + hashlib.sha256(source_key.encode()).hexdigest(),
    )


def expand_bundle(job):
    blob = Blob.objects.get(pk=job.payload["blob_sha"])
    result = call("upload_members_partial", bytes(blob.data), job.payload["name"])
    members, rejected, archive_error = result.get("members"), result.get("rejected"), result.get("archive_error")
    if (not isinstance(members, list) or not isinstance(rejected, list)
            or not isinstance(archive_error, str)
            or len(members) + len(rejected) > settings.MICE_IMPORT_MAX_OBJECTS):
        raise ValueError("Invalid bundle response")
    if archive_error:
        if archive_error not in ARCHIVE_ERRORS or members or rejected:
            raise ValueError("Invalid archive refusal")
        with transaction.atomic():
            locked_current(job.pk, job.token)
            record_rejection(ZIP_PREFIX, job.payload["name"], ARCHIVE_ERRORS[archive_error],
                             identity=job.payload["source_key"] + ":archive")
            finish(job.pk, job.token, {"message_ids": [], "accepted": 0, "rejected": 1,
                                       "archive_error": archive_error})
        return
    if not members and not rejected:
        raise ValueError("Empty bundle response")
    decoded, total, names = [], 0, set()

    def validate_name(name):
        if not isinstance(name, str):
            raise ValueError("Invalid bundle member")
        path = PurePosixPath(name)
        if (not name or len(name) > 1024 or path.is_absolute() or ".." in path.parts
                or "\\" in name or ":" in name or name in names):
            raise ValueError("Invalid bundle member")
        names.add(name)
        return path

    for name, encoded in members:
        if validate_name(name).suffix.lower() not in {".eml", ".msg"}:
            raise ValueError("Invalid bundle member")
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        if not 0 < len(data) <= settings.MICE_MAX_MESSAGE_BYTES:
            raise ValueError("Bundle member limit")
        decoded.append((name, data))
    for row in rejected:
        if not isinstance(row, dict):
            raise ValueError("Invalid member refusal")
        validate_name(row.get("name"))
        if row.get("reason") not in MEMBER_ERRORS or type(row.get("size")) is not int or row["size"] < 0:
            raise ValueError("Invalid member refusal")
        total += row["size"]
    if total > settings.MICE_IMPORT_MAX_BYTES:
        raise ValueError("Bundle expansion limit")
    # Acceptance and rejection records share one fenced atomic commit.
    # A parser/security/transport failure cannot cause partial DB writes.
    with transaction.atomic():
        locked_current(job.pk, job.token)
        ids = []
        for index, (name, data) in enumerate(decoded):
            key = "bundle-member:" + hashlib.sha256(
                f"{job.payload['source_key']}:{index}:{name}".encode()
            ).hexdigest()
            record = accept(data, "upload", key, name)
            ids.append(record.message_id)
        for row in rejected:
            record_rejection(ZIP_PREFIX, job.payload["name"] + " / " + row["name"],
                             MEMBER_ERRORS[row["reason"]] + f" ({row['size']} байт)",
                             identity=job.payload["source_key"] + ":member:" + row["name"])
        finish(job.pk, job.token, {"message_ids": ids, "accepted": len(ids), "rejected": len(rejected)})
