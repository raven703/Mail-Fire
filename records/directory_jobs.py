"""Durable, administrator-approved directory operations in the existing worker."""
from datetime import timedelta
from uuid import uuid4

from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.ad_client import DirectoryError, load_config, read_directory
from records.directory_sources import source_config
from records.models import DirectorySource, Setting

KIND = "maintenance.directory_operation"
SALT = "mice.directory.operation"
TTL = 600
ACTIVE = (WorkItem.Status.PENDING, WorkItem.Status.RUNNING)


def namespace(source):
    return str(source.pk) if source else "local"


def busy(source, exclude=None):
    return WorkItem.objects.filter(kind__in=[KIND, "maintenance.directory_sync"],
                                   payload__source=namespace(source), status__in=ACTIVE).exclude(pk=exclude).exists()


def approval(token, source, actor):
    try:
        value = signing.loads(token, salt=SALT, max_age=TTL)
        job = WorkItem.objects.get(pk=value["job"], kind=KIND, status=WorkItem.Status.DONE,
                                   payload__actor=str(actor), payload__source=namespace(source),
                                   payload__action="preview", finished_at__gte=timezone.now() - timedelta(seconds=TTL))
        if job.output.get("status") != "ok" or not job.output.get("digest"):
            raise ValueError()
        return job
    except (signing.BadSignature, WorkItem.DoesNotExist, KeyError, ValueError, TypeError):
        raise DirectoryError("Предпросмотр истёк или недоступен. Выполните его снова.") from None


@transaction.atomic
def submit(source, actor, action, token=""):
    if action not in {"test", "preview", "apply"}:
        raise DirectoryError("Неизвестное действие.")
    if source:
        source = DirectorySource.objects.select_for_update().get(pk=source.pk)
        if not source.enabled:
            raise DirectoryError("Источник отключён.")
    else:
        Setting.objects.get_or_create(pk="directory_local_operation", defaults={"value": {}})
        Setting.objects.select_for_update().get(pk="directory_local_operation")
    if busy(source):
        raise DirectoryError("Операция этого источника уже выполняется.")
    preview = approval(token, source, actor) if action == "apply" else None
    return enqueue(KIND, {"source": namespace(source), "actor": str(actor), "action": action,
                          "revision": source.revision if source else 0,
                          "preview": str(preview.pk) if preview else ""}, "directory-operation:" + str(uuid4()), max_attempts=1)


def run(job):
    from identity.models import User
    from records.ad_directory import apply_plan, fingerprint, read_plan, summarize, visible_changes

    try:
        actor = User.objects.filter(pk=job.payload["actor"]).first()
        if not actor or not actor.has_perm("identity.administer"):
            raise DirectoryError("Недостаточно прав для операции.")
        source = None
        if job.payload["source"] != "local":
            source = DirectorySource.objects.filter(pk=job.payload["source"], enabled=True,
                                                     revision=job.payload["revision"]).first()
            if source is None:
                raise DirectoryError("Источник отключён или изменён. Повторите предпросмотр.")
        config = source_config(source) if source else load_config()
        if config is None:
            raise DirectoryError("Локальный источник не настроен.")
        with transaction.atomic():
            current = locked_current(job.pk, job.token)
            current.output = {"phase": "Чтение каталога"}
            current.save(update_fields=["output"])
        people = read_directory(config)
        with transaction.atomic():
            locked_current(job.pk, job.token)
            if source:
                source = DirectorySource.objects.select_for_update().get(pk=source.pk)
                if not source.enabled or source.revision != config.revision:
                    raise DirectoryError("Настройки источника изменились.")
            if not User.objects.get(pk=actor.pk).has_perm("identity.administer"):
                raise DirectoryError("Недостаточно прав для операции.")
            action = job.payload["action"]
            result = {"status": "ok", "total": len(people)}
            if action == "preview":
                plan = read_plan(people, source=config.source if config.revision else None)
                result.update(summary=summarize(plan), people=list(visible_changes(plan)), digest=fingerprint(config, plan))
            elif action == "apply":
                preview = WorkItem.objects.select_for_update().get(pk=job.payload["preview"])
                if preview.finished_at < timezone.now() - timedelta(seconds=TTL) or preview.output.get("consumed"):
                    raise DirectoryError("Предпросмотр истёк или уже применён.")
                result["summary"] = apply_plan(config, people, preview.output["digest"], actor.pk)
                preview.output = {"status": "ok", "consumed": True}
                preview.save(update_fields=["output"])
            finish(job.pk, job.token, result)
    except (DirectoryError, IntegrityError) as exc:
        reason = str(exc) if isinstance(exc, DirectoryError) else "Данные изменились. Повторите предпросмотр."
        with transaction.atomic():
            locked_current(job.pk, job.token)
            finish(job.pk, job.token, {"status": "error", "reason": reason})