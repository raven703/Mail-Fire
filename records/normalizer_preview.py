"""Short-lived administrator preview on the existing Neural worker."""
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current

KIND = "normalizer.preview"
TTL = timedelta(minutes=10)
# Interactive preview bound, not a document-analysis limit.
MAX_PREVIEW_CHARS = 8000


@transaction.atomic
def queue(actor, text, config):
    from django.db import connection
    if not actor.has_perm("identity.administer"):
        raise ValueError("Недостаточно прав")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_PREVIEW_CHARS:
        raise ValueError(f"Введите текст (до {MAX_PREVIEW_CHARS} символов для пробного окна).")
    # Serialize requests for the actor, not all normalizer settings.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ["normalizer-preview:" + str(actor.pk)])
    if WorkItem.objects.filter(kind=KIND, payload__actor=str(actor.pk),
            status__in=["PENDING", "RUNNING"], created_at__gte=timezone.now()-TTL).exists():
        raise ValueError("Предыдущая проверка ещё выполняется.")
    return enqueue(KIND, {"actor": str(actor.pk), "text": text, "config": config},
                   "normalizer-preview:" + uuid4().hex, max_attempts=1)


def run(job):
    from identity.models import User
    from app.normalizer_pipeline import preview
    actor = User.objects.filter(pk=job.payload["actor"], is_active=True).first()
    if actor is None or not actor.has_perm("identity.administer") or job.created_at < timezone.now()-TTL:
        raise ValueError("Preview expired or unauthorized")
    output = preview(job.payload["text"], job.payload["config"])
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        current.payload = {"actor": job.payload["actor"]}
        current.save(update_fields=["payload"])
        finish(job.pk, job.token, output)


def status(actor, job_id):
    from uuid import UUID
    if not actor.is_active or not actor.has_perm("identity.administer"):
        return None
    try:
        job_id = UUID(str(job_id))
    except (ValueError, TypeError):
        return None
    job = WorkItem.objects.filter(pk=job_id, kind=KIND, payload__actor=str(actor.pk),
                                  created_at__gte=timezone.now()-TTL).first()
    if job is None:
        return None
    return {"id": str(job.pk), "status": job.status,
            "result": job.output if job.status == WorkItem.Status.DONE else None,
            "error": job.error if job.status == WorkItem.Status.DEAD else ""}


@transaction.atomic
def purge_expired():
    from pipeline.services import cancel
    expired = WorkItem.objects.filter(queue="neural", kind=KIND, created_at__lt=timezone.now()-TTL).exclude(payload={}, output={})
    # Fence expired waiting/running previews through the ordinary cancellation
    # service. Late deliveries cannot regain ownership.
    pending = list(expired.filter(status__in=["PENDING", "RUNNING"])
                   .select_for_update(skip_locked=True).order_by("created_at")[:100])
    for job in pending:
        cancel(job.pk)
    expired.filter(status__in=["DONE", "DEAD", "CANCELLED"]).update(payload={}, output={})
