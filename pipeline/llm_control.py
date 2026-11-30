"""Native LLM configuration/readiness and synthetic connectivity checks."""
import hashlib
import json
import uuid

from django.db import transaction
from django.utils import timezone

from app.llm_analyzer import DEFAULTS, analyze_configured, valid_base_url
from app.text_normalizer import DEFAULTS as NORMALIZER_DEFAULTS
from pipeline.models import WorkItem
from pipeline.resources import service_state
from pipeline.services import enqueue, finish
from records.models import Metric, Setting


def configuration():
    row = Setting.objects.filter(pk="llm_analyzer").first()
    return DEFAULTS | (row.value if row and isinstance(row.value, dict) else {})


def deployment_allowed():
    from pipeline.inference import enabled
    return enabled("llm")


def endpoint_ready(options):
    return valid_base_url(options.get("base_url")) and bool(options.get("model"))


def configured(options):
    return bool(options.get("enabled") and options.get("allow_external_content")
                and endpoint_ready(options)
                and options.get("routing") in {"selected", "uncertain", "both"}
                and (options.get("routing") != "selected" or options.get("categories")))


def active(options=None):
    if not deployment_allowed():
        return False
    return configured(configuration() if options is None else DEFAULTS | options)


def current_matches(snapshot):
    # Queued work must not send email to an endpoint after consent is revoked,
    # settings change, or the deployment gate is switched off.
    if not deployment_allowed():
        return False
    options = configuration()
    return configured(options) and options == (DEFAULTS | snapshot)


def fingerprint(options):
    return hashlib.sha256(json.dumps(options, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def readiness(options=None):
    options = configuration() if options is None else options
    sample = Metric.objects.filter(service="llm", values__has_key="sample_at").order_by("-created_at", "-pk").first()
    worker = service_state(sample, timezone.now())
    probe = WorkItem.objects.filter(kind="llm.probe", payload__fingerprint=fingerprint(options)).order_by("-created_at", "-pk").first()
    gate = deployment_allowed()
    label = ("Отключён" if not options.get("enabled") else
             "Запрещён развёртыванием" if not gate else
             "Настройка не завершена" if not configured(options) else
             "Worker не подтверждён" if worker not in {"ready", "running"} else
             "Включён")
    return {"label": label, "gate": gate, "worker": worker, "worker_ready": worker in {"ready", "running"},
            "configured": configured(options), "probe": probe,
            "endpoint_ready": endpoint_ready(options)}


@transaction.atomic
def schedule_probe(options, actor):
    if not deployment_allowed() or not endpoint_ready(options):
        raise ValueError("LLM deployment or endpoint unavailable")
    digest = fingerprint(options)
    # Serialize per configuration through the existing settings row.
    Setting.objects.select_for_update().get(pk="llm_analyzer")
    existing = WorkItem.objects.filter(kind="llm.probe", payload__fingerprint=digest,
                                      status__in=["PENDING", "RUNNING"]).first()
    if existing:
        return existing
    return enqueue("llm.probe", {"fingerprint": digest, "actor": str(actor)},
                   "llm-probe:" + uuid.uuid4().hex, max_attempts=1)


def run_probe(job):
    options = configuration()
    if not deployment_allowed() or not endpoint_ready(options) or fingerprint(options) != job.payload["fingerprint"]:
        finish(job.pk, job.token, {"status": "SKIPPED", "error": "Конфигурация изменилась или LLM недоступен"})
        return
    # A probe never loads a message, attachment or existing finding. The
    # synthetic category and sentence are fixed; no real-mail consent needed.
    probe_options = options | {"enabled": True, "allow_external_content": True,
                               "routing": "selected", "categories": ["connectivity-test"],
                               "timeout_seconds": min(30, options["timeout_seconds"])}
    _, errors = analyze_configured("Synthetic connectivity check. No real email data.", [], probe_options,
                                   NORMALIZER_DEFAULTS | {"enabled": False},
                                   {"connectivity-test": "Synthetic test category"})
    finish(job.pk, job.token, {"status": "ERROR" if errors else "OK",
                              "error": errors[0] if errors else ""})
