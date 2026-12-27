from datetime import timedelta
import logging

from celery.exceptions import Reject
from django.db import OperationalError, transaction
from django.utils import timezone

from mice.celery import app
from pipeline.handlers import handlers
from pipeline.mail_exclusions import ScopeChanged
from pipeline.models import PeriodicSchedule, WorkItem
from pipeline.services import StaleAttempt, claim, enqueue, fail, defer, reject
from records.result_cache import CacheBusy
from pipeline.parser_errors import ParserUnavailable, ParserRejected

logger = logging.getLogger(__name__)


@app.task(name="pipeline.purge_ocr_tests", ignore_result=True, soft_time_limit=15, time_limit=20)
def purge_ocr_tests():
    from records.ocr_settings import purge
    purge()


@app.task(name="pipeline.warm_workspace", ignore_result=True, soft_time_limit=12, time_limit=15)
def warm_workspace():
    from time import perf_counter
    from records.models import Metric
    from records.workspace_options import options
    from records.workspace_summary import refresh_batch
    values = options()
    if values["projection"]:
        started = perf_counter()
        count = refresh_batch(hours=values["hot_hours"], limit=values["warm_batch"])
        Metric.objects.create(service="workspace-warm", values={
            "rows": count, "duration_ms": round((perf_counter() - started) * 1000, 1),
            "hours": values["hot_hours"], "limit": values["warm_batch"]})


@app.task(bind=True, name="pipeline.execute", ignore_result=True)
def execute(self, job_id):
    job = None
    try:
        job = claim(job_id, self.request.hostname or "unknown")
        if job is None:
            return
        queue, handler = handlers[job.kind]
        if queue != job.queue:
            raise ValueError("Handler queue mismatch")
        if queue == "neural":
            from app.neural_threads import configure
            configure()
        handler(job)
        # A handler must commit effects and completion atomically, never return
        # implicitly successful work after losing its ownership token.
        if WorkItem.objects.filter(pk=job.pk, token=job.token, status=WorkItem.Status.RUNNING).exists():
            raise RuntimeError("Handler did not commit completion")
    except StaleAttempt:
        return
    except WorkItem.DoesNotExist:
        raise Reject("Unknown job identifier", requeue=False) from None
    except OperationalError as exc:
        raise Reject(type(exc).__name__, requeue=True) from exc
    except (ScopeChanged, CacheBusy) as exc:
        try:
            defer(job.pk, job.token, str(exc), 1)
        except OperationalError as db_error:
            raise Reject(type(db_error).__name__, requeue=True) from db_error
    except (ParserUnavailable, ParserRejected) as exc:
        if job is None:
            raise Reject("Parser failure without ownership", requeue=False) from None
        try:
            if isinstance(exc, ParserUnavailable):
                defer(job.pk, job.token, str(exc), exc.retry_after)
            elif job.kind == "analysis.analyze" and exc.reason in {"sandbox_timeout", "sandbox_failed"}:
                # A per-request failure is bounded by normal attempt limits,
                # not the dependency-outage deferral budget.
                fail(job.pk, job.token, str(exc))
            else:
                reject(job.pk, job.token, str(exc))
        except OperationalError as db_error:
            raise Reject(type(db_error).__name__, requeue=True) from db_error
    except Exception as exc:
        if job is None:
            raise Reject(type(exc).__name__, requeue=False) from exc
        try:
            if job.kind == 'models.import':
                from app.trainer_package import PackageCompatibilityError
                # Import errors concern administrator-supplied packages, not mail contents.
                # Bound persisted text and retain the traceback only in worker logs.
                message = f'{type(exc).__name__}: {exc}'
                logger.exception('Model import failed job=%s attempt=%s reason=%s',
                                 job.pk, job.attempts, message[:2000])
                with transaction.atomic():
                    from pipeline.services import locked_current
                    current = locked_current(job.pk, job.token)
                    current.output = {'error_detail': message[:4000]}
                    current.save(update_fields=['output'])
                    if isinstance(exc, PackageCompatibilityError):
                        reject(job.pk, job.token, message[:160])
                    else:
                        fail(job.pk, job.token, message[:160])
            elif job.kind in {"training.model", "training.neural"}:
                from app.training_diagnostics import training_error
                message, stack, deterministic = training_error(exc)
                logger.error("Training failed job=%s attempt=%s reason=%s stack=%s",
                             job.pk, job.attempts, message, stack)
                if deterministic:
                    reject(job.pk, job.token, message)
                else:
                    fail(job.pk, job.token, message)
            elif job.kind == "models.onnx_export":
                from traceback import extract_tb
                from records.onnx_models import export_error_detail
                frames = extract_tb(exc.__traceback__)
                message = export_error_detail(exc, frames)
                # Approved examples may contain confidential mail. Log the
                # stack without locals or unreviewed exception text.
                logger.error("ONNX export failed job=%s reason=%s stack=%s",
                             job.pk, message, [(f.filename, f.lineno, f.name) for f in frames])
                fail(job.pk, job.token, message[:160])
            else:
                fail(job.pk, job.token, type(exc).__name__)
        except OperationalError as db_error:
            raise Reject(type(db_error).__name__, requeue=True) from db_error


@app.task(name="pipeline.periodic", ignore_result=True, soft_time_limit=15, time_limit=20)
def periodic(schedule_id):
    # Beat publishes the schedule identifier only. Payloads live in PostgreSQL.
    with transaction.atomic():
        schedule = PeriodicSchedule.objects.select_for_update().get(pk=schedule_id)
        now = timezone.now()
        if not schedule.enabled or schedule.next_due > now:
            return
        enqueue(schedule.kind, {}, f"periodic:{schedule.pk}:{schedule.next_due.isoformat()}")
        schedule.next_due = now + timedelta(seconds=schedule.interval_seconds)
        schedule.save(update_fields=["next_due"])
