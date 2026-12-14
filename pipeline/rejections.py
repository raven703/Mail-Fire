"""Metadata-only intake refusals. Never create Message/MailEvent for rejected data."""
import hashlib
from uuid import uuid4

from records.models import ImportRecord

STATUS = "REJECTED"
SMTP_PREFIX = "smtp-rejected:"
UPLOAD_PREFIX = "upload-rejected:"
ZIP_PREFIX = "zip-rejected:"


def record_rejection(prefix, name, reason, *, identity=None):
    key = prefix + (hashlib.sha256(identity.encode()).hexdigest() if identity else uuid4().hex)
    return ImportRecord.objects.get_or_create(
        source_key=key,
        defaults={"name": name[:1024], "status": STATUS, "error": reason[:1024]},
    )[0]


def smtp_rejections():
    return ImportRecord.objects.filter(status=STATUS, source_key__startswith=SMTP_PREFIX,
                                       message__isnull=True)
