"""One bounded due source per maintenance job; no directory I/O in DLP."""
from django.db import IntegrityError, transaction
from django.utils import timezone

from pipeline.services import finish, locked_current
from records.ad_client import DirectoryError, read_directory
from records.ad_directory import apply_plan, fingerprint, read_plan, summarize
from records.directory_sources import due_source, record_run, source_config
from records.models import DirectorySource


def maintain(job):
    # Claim the due source before leaving the transaction. A temporary outage
    # should never trigger a tight retry loop or clear existing catalog data.
    with transaction.atomic():
        locked_current(job.pk, job.token)
        source = due_source()
        if source is None:
            finish(job.pk, job.token, {"status": "idle"})
            return
        # Share the source lock with HTTP submissions; never overlap imports.
        source = DirectorySource.objects.select_for_update().get(pk=source.pk)
        from records.directory_jobs import busy
        if busy(source, exclude=job.pk):
            finish(job.pk, job.token, {"status": "busy"})
            return
        current = locked_current(job.pk, job.token)
        current.payload = {**current.payload, "source": str(source.pk)}
        current.save(update_fields=["payload"])
        updated = DirectorySource.objects.filter(pk=source.pk, revision=source.revision,
                                                last_attempt=source.last_attempt,
                                                enabled=True, auto_sync=True).update(last_attempt=timezone.now())
        if not updated:
            finish(job.pk, job.token, {"status": "busy"})
            return
    try:
        config = source_config(source)
        people = read_directory(config)
        plan = read_plan(people, source=config.source)
        # Disappearance from a complete result may be a changed OU/filter.
        # Require explicit admin preview before deactivating absent records.
        if summarize(plan).get("employees_deactivated"):
            raise DirectoryError("В каталоге отсутствуют ранее импортированные сотрудники. Требуется подтверждение предварительного просмотра.")
        with transaction.atomic():
            locked_current(job.pk, job.token)
            summary = apply_plan(config, people, fingerprint(config, plan), "system")
            finish(job.pk, job.token, {"status": "ok", **summary})
    except (DirectoryError, IntegrityError) as exc:
        reason = str(exc) if isinstance(exc, DirectoryError) else "Конфликт записей. Повторите предварительный просмотр."
        with transaction.atomic():
            locked_current(job.pk, job.token)
            record_run(source, "error", {"reason": reason})
            finish(job.pk, job.token, {"status": "error"})
