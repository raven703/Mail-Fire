"""Bounded technical retention on the existing durable maintenance worker."""

from copy import deepcopy
from datetime import datetime, timedelta
from time import monotonic

from django import forms
from django.db import OperationalError, connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from pipeline.config import TECHNICAL_RETENTION_KIND, TECHNICAL_RETENTION_SCHEDULE
from pipeline.models import Attempt, Dispatch, PeriodicSchedule, WorkItem
from pipeline.services import finish, locked_current
from policy_engine.models import Evaluation
from records.models import Audit, Diagnostic, Message, Metric, Setting

CONFIG_KEY = "technical_retention"
RESULT_KEY = "technical_retention_result"
DEFAULTS = {"mode": "preview", "periodic_hours": 24, "done_days": 7, "failed_days": 30,
            "metrics_days": 7, "logs_days": 14, "interval_minutes": 60}
BATCH_SIZE = 1000
TIME_BUDGET = 20
PERIODIC = {
    "maintenance.resources": "9f644100-0000-4000-8000-000000000001",
    "maintenance.recover": "9f644100-0000-4000-8000-000000000002",
    "maintenance.retention": "9f644100-0000-4000-8000-000000000003",
    TECHNICAL_RETENTION_KIND: TECHNICAL_RETENTION_SCHEDULE,
}
# These keys are generated only by fenced upstream handlers, in the same
# transaction that finishes the parent. UI and import request keys stay intact.
INTERNAL_STAGES = {
    "extraction.extract": "extract:", "ocr.complete": "ocr:", "ocr.deep": "ocr-deep:", "detection.detect": ("detect:", "detect-native:"),
    "visual.detect": "visual-detect:", "semantic.detect": "semantic-detect:", "horizon.infer": "horizon:", "ml.infer": "inference:",
    "neural.infer": "inference:", "llm.infer": ("inference:", "llm:"),
}
TYPES = (
    ("periodic", "Успешные сборы ресурсов и восстановления"),
    ("done", "Прочие успешные задания"),
    ("failed", "Окончательные ошибки"),
    ("metrics", "Метрики ресурсов"),
    ("diagnostics", "Техническая диагностика"),
)


class TechnicalRetentionForm(forms.Form):
    mode = forms.ChoiceField(label="Режим", choices=[
        ("preview", "Только подсчёт"), ("delete", "Удаление по срокам"), ("off", "Приостановлена"),
    ])
    periodic_hours = forms.IntegerField(min_value=1, max_value=8760, label="Сбор ресурсов и восстановление, часов")
    done_days = forms.IntegerField(min_value=1, max_value=36500, label="Прочие успешные задания, суток")
    failed_days = forms.IntegerField(min_value=1, max_value=36500, label="Окончательные ошибки, суток")
    metrics_days = forms.IntegerField(min_value=1, max_value=36500, label="Метрики ресурсов, суток")
    logs_days = forms.IntegerField(min_value=1, max_value=36500, label="Техническая диагностика, суток")
    interval_minutes = forms.IntegerField(min_value=15, max_value=10080, label="Интервал запуска, минут")


def configuration():
    stored = Setting.objects.filter(pk=CONFIG_KEY).values_list("value", flat=True).first()
    form = TechnicalRetentionForm(DEFAULTS | (stored or {}))
    if not form.is_valid():
        raise ValueError("Invalid technical retention configuration")
    return form.cleaned_data


@transaction.atomic
def save_configuration(values, actor):
    schedule = PeriodicSchedule.objects.select_for_update().get(pk=TECHNICAL_RETENTION_SCHEDULE)
    interval = values["interval_minutes"] * 60
    enabled = values["mode"] != "off"
    if interval != schedule.interval_seconds or enabled != schedule.enabled:
        schedule.interval_seconds = interval
        schedule.enabled = enabled
        schedule.next_due = timezone.now() + timedelta(seconds=interval)
        schedule.save(update_fields=["enabled", "interval_seconds", "next_due"])
    Setting.objects.update_or_create(pk=CONFIG_KEY, defaults={"value": values})
    Audit.objects.create(actor=actor, action="technical_retention_config", target=CONFIG_KEY, details=values)


def periodic_key(kind):
    return Q(kind=kind, deduplication_key__startswith=f"periodic:{PERIODIC[kind]}:")


def job_rows(kind, cutoff, current_id):
    status = WorkItem.Status.DEAD if kind == "failed" else WorkItem.Status.DONE
    rows = (WorkItem.objects.filter(status=status, finished_at__lt=cutoff, deadline__isnull=True)
            .exclude(pk=current_id).filter(
                ~Exists(Dispatch.objects.filter(job_id=OuterRef("pk"), published_at__isnull=True)),
                ~Exists(Attempt.objects.filter(job_id=OuterRef("pk"), finished_at__isnull=True)),
                ~Exists(Evaluation.objects.filter(job_id=OuterRef("pk"))),
            ))
    if kind == "periodic":
        return rows.filter(periodic_key("maintenance.resources") | periodic_key("maintenance.recover"))
    if kind == "failed":
        # Other DEAD and all CANCELLED work are manually retryable.
        return rows.filter(kind=TECHNICAL_RETENTION_KIND)

    internal = Q()
    for stage, prefixes in INTERNAL_STAGES.items():
        for prefix in (prefixes,) if isinstance(prefixes, str) else prefixes:
            internal |= Q(kind=stage, deduplication_key__startswith=prefix)
    busy = (WorkItem.objects.exclude(status=WorkItem.Status.DONE)
            .alias(mail=KeyTextTransform("message_id", "payload")).filter(mail=OuterRef("mail")))
    closed = Message.objects.filter(pk=OuterRef("mail"), legal_hold=False, status__in=["ANALYZED", "PARTIAL"])
    return rows.alias(mail=KeyTextTransform("message_id", "payload"), closed_mail=Exists(closed), busy_mail=Exists(busy)).filter(
        Q(kind=TECHNICAL_RETENTION_KIND) | periodic_key("maintenance.retention")
        | (internal & Q(closed_mail=True, busy_mail=False)),
    )


def candidate_rows(kind, as_of, config, current_id):
    if kind == "metrics":
        return Metric.objects.filter(created_at__lt=as_of - timedelta(days=config["metrics_days"])), "created_at"
    if kind == "diagnostics":
        return Diagnostic.objects.filter(created_at__lt=as_of - timedelta(days=config["logs_days"])), "created_at"
    cutoff = as_of - (timedelta(hours=config["periodic_hours"]) if kind == "periodic"
                      else timedelta(days=config["failed_days" if kind == "failed" else "done_days"]))
    return job_rows(kind, cutoff, current_id), "finished_at"


def protected_jobs(identifiers):
    keys = [str(identifier) for identifier in identifiers]
    protected = set(Audit.objects.filter(target__in=keys).values_list("target", flat=True))
    # The successful/failed stages for one message are already protected as a
    # chain. Also honor explicit upstream pointers in old or unresolved jobs.
    links = ("parse_job_id", "analysis_job_id", "extraction_job_id", "ocr_job_id")
    linked = Q()
    for link in links:
        linked |= Q(**{f"payload__{link}__in": keys})
    unresolved = WorkItem.objects.exclude(status=WorkItem.Status.DONE).filter(linked)
    for payload in unresolved.values_list("payload", flat=True).iterator():
        protected.update(str(payload.get(link)) for link in links)
    return [identifier for identifier in identifiers if str(identifier) not in protected]


def lock_finished_messages(rows):
    message_ids = list(rows.filter(kind__in=INTERNAL_STAGES).annotate(
        message_key=KeyTextTransform("message_id", "payload"),
    ).values_list("message_key", flat=True).distinct())
    if not message_ids:
        return rows
    available = list(Message.objects.select_for_update(skip_locked=True).filter(
        pk__in=message_ids, legal_hold=False, status__in=["ANALYZED", "PARTIAL"],
    ).values_list("pk", flat=True))
    return rows.filter(~Q(kind__in=INTERNAL_STAGES) | Q(payload__message_id__in=available))


@transaction.atomic
def batch(job, kind, progress, deadline):
    current = locked_current(job.pk, job.token)
    with connection.cursor() as cursor:
        milliseconds = max(1, min(2000, int((deadline - monotonic()) * 1000)))
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(milliseconds)])
        cursor.execute("SET LOCAL lock_timeout = '100ms'")
    if configuration() != progress["config"]:
        return False
    rows, age = candidate_rows(kind, datetime.fromisoformat(progress["as_of"]), progress["config"], job.pk)
    scan = rows.order_by(age, "pk")
    if position := progress["positions"].get(kind):
        stamp, identifier = position
        stamp = datetime.fromisoformat(stamp)
        scan = scan.filter(Q(**{f"{age}__gt": stamp}) | Q(**{age: stamp, "pk__gt": identifier}))
    apply = progress["mode"] == "delete"
    if apply:
        scan = scan.select_for_update(skip_locked=True, of=("self",))
    page = list(scan.values_list(age, "pk")[:BATCH_SIZE])
    identifiers = [identifier for _, identifier in page]
    if identifiers:
        if age == "finished_at":
            identifiers = protected_jobs(identifiers)
        eligible = rows.filter(pk__in=identifiers)
        if apply and age == "finished_at":
            eligible = lock_finished_messages(eligible)
        count = eligible.count()
        totals = progress["totals"].setdefault(kind, {"candidates": 0, "deleted": 0})
        totals["candidates"] += count
        if apply and count:
            _, deleted = eligible.delete()
            totals["deleted"] += deleted.get(eligible.model._meta.label, 0)
            for key, model in (("attempts", Attempt), ("dispatches", Dispatch)):
                progress["dependents"][key] += deleted.get(model._meta.label, 0)
        stamp, identifier = page[-1]
        progress["positions"][kind] = [stamp.isoformat(), str(identifier)]
    if len(page) < BATCH_SIZE:
        progress["completed"].append(kind)
    current.output = progress
    current.save(update_fields=["output"])
    return True


def cleanup(job):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(hashtext('mice-technical-retention'))")
        acquired = cursor.fetchone()[0]
    if not acquired:
        finish(job.pk, job.token, {"skipped": "already_running"})
        return
    try:
        config = configuration()
        started = timezone.now()
        progress = job.output or {"mode": "preview" if job.payload.get("dry_run") else config["mode"],
                                  "config": config, "as_of": started.isoformat(), "positions": {}, "completed": [],
                                  "totals": {}, "dependents": {"attempts": 0, "dispatches": 0}}
        if progress["mode"] == "off":
            finish(job.pk, job.token, {"skipped": "disabled"})
            return
        deadline = monotonic() + TIME_BUDGET
        issue = ""
        timed_out = set()
        pending = [kind for kind, _ in TYPES if kind not in progress["completed"]]
        while pending and monotonic() < deadline:
            kind = pending.pop(0)
            checkpoint = deepcopy(progress)
            try:
                if not batch(job, kind, checkpoint, deadline):
                    issue = "configuration_changed"
                    break
                progress = checkpoint
            except OperationalError as error:
                if getattr(error.__cause__, "sqlstate", None) not in {"55P03", "57014"}:
                    raise
                # The transaction rolled back. Discard its uncommitted counters.
                timed_out.add(kind)
            if kind not in progress["completed"] and kind not in timed_out:
                pending.append(kind)
        if not issue and (pending or timed_out):
            issue = "time_limit"
        ended = timezone.now()
        summary = {"mode": progress["mode"], "finished_at": ended.isoformat(), "issue": issue,
                   "duration_ms": max(0, round(1000 * (ended - datetime.fromisoformat(progress["as_of"])).total_seconds())),
                   "totals": {kind: progress["totals"].get(kind, {"candidates": 0, "deleted": 0}) for kind, _ in TYPES},
                   "dependents": progress["dependents"]}
        with transaction.atomic():
            finish(job.pk, job.token, summary)
            key = "preview" if summary["mode"] == "preview" else "last"
            previous = Setting.objects.filter(pk=RESULT_KEY).values_list("value", flat=True).first() or {}
            Setting.objects.update_or_create(pk=RESULT_KEY, defaults={"value": previous | {key: summary}})
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(hashtext('mice-technical-retention'))")
