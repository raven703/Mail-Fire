"""Explicit runnable handlers. Unported analysis stages are never fake-success tasks."""

from django.db import connection, transaction
from django.utils import timezone

from pipeline.config import TECHNICAL_RETENTION_KIND
from pipeline.resource_history import latest_resource_samples
from pipeline.resources import collect_probes, cpu_usage, memory_events
from pipeline.services import finish, locked_current, recover
from records.models import Metric


def sample_resources(job):
    now = timezone.now()
    probes = collect_probes(now)
    with transaction.atomic():
        locked_current(job.pk, job.token)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('mice-resource-sampler'))")
        previous = {row.service: row for row in latest_resource_samples()}
        samples = []
        for service, (recorded, values) in probes.items():
            last = previous.get(service)
            if last and (last.values["sample_at"] > values["sample_at"] or
                         (last.values["sample_at"] == values["sample_at"] and
                          last.values.get("instance") == values.get("instance"))):
                continue
            values["cpu_percent"] = cpu_usage(values, last.values if last else None)
            memory_events(values, last.values if last else None)
            samples.append(Metric(service=service, created_at=recorded, values=values))
        Metric.objects.bulk_create(samples)
        finish(job.pk, job.token, {"sampled": len(samples), "available": sorted(probes)})


def recover_deliveries(job):
    with transaction.atomic():
        locked_current(job.pk, job.token)
        count = recover()
        from records.normalizer_preview import purge_expired
        purge_expired()
        from records.visual_references import purge_searches
        purge_searches()
        finish(job.pk, job.token, {"recovered": count})


def cleanup_retention(job):
    from records.retention import cleanup

    cleanup(job)


def index_mail_threads(job):
    from records.thread_index import maintain

    maintain(job)


def sync_directory_sources(job):
    from records.directory_scheduler import maintain

    maintain(job)


def directory_operation(job):
    from records.directory_jobs import run

    run(job)


def process_ueba(job):
    from records.ueba import maintain

    maintain(job)


def index_communications(job):
    from records.communications import maintain

    maintain(job)


def cleanup_technical_retention(job):
    from records.technical_retention import cleanup

    cleanup(job)


def evaluate_policy(job):
    from policy_engine.service import evaluate

    evaluate(job)


def reevaluate_batch(job):
    from policy_engine.service import reevaluate_batch as run

    run(job)


def parse_message(job):
    from pipeline.ingestion import parse

    parse(job)


def expand_bundle(job):
    from pipeline.bundles import expand_bundle as expand

    expand(job)


def extract_message(job):
    from pipeline.extraction import extract

    extract(job)


def detect_message(job):
    from pipeline.detection import detect

    detect(job)


def complete_ocr(job):
    from pipeline.ocr import complete

    complete(job)


def deliver_notification(job):
    from pipeline.notifications import deliver

    deliver(job)


def test_email_notification(job):
    from pipeline.incident_email import deliver_test

    deliver_test(job)


def train_model(job):
    from records.model_management import train_job

    train_job(job)


def reindex_semantic(job):
    from records.semantic import reindex

    reindex(job)


def detect_semantic(job):
    from pipeline.semantic_detection import run

    run(job)


def detect_visual(job):
    from pipeline.visual_detection import run
    run(job)


def index_visual_reference(job):
    from pipeline.visual_detection import index_reference
    index_reference(job)


def index_visual_archive(job):
    from pipeline.visual_detection import index_archive
    index_archive(job)


def search_visual(job):
    from pipeline.visual_detection import search
    search(job)


def search_semantic(job):
    from records.semantic import search_job

    search_job(job)


def collect_garbage(job):
    from records.garbage_collection import collect

    collect(job)


def infer_optional(job):
    from pipeline.inference import run

    run(job)


def probe_llm(job):
    from pipeline.llm_control import run_probe
    run_probe(job)


def validate_horizon_onnx(job):
    from records.onnx_horizon import run_validation
    run_validation(job)


def export_onnx_model(job):
    from records.onnx_models import run_export
    run_export(job)


def import_models(job):
    from records.trainer_views import run_import
    run_import(job)


def analyze_message(job):
    from pipeline.analysis import analyze

    analyze(job)



def detect_grouped(job):
    from pipeline.grouped_detection import run
    run(job)


def adjudicate_grouped(job):
    from pipeline.grouped_detection import adjudicate
    adjudicate(job)


def prepare_grouped_trial(job):
    from policy_engine.group_pages import prepare_trial
    prepare_trial(job)


def preview_normalizer(job):
    from records.normalizer_preview import run
    run(job)


handlers = {
    "normalizer.preview": ("neural", preview_normalizer),
    "analysis.grouped": ("analysis", detect_grouped),
    "neural.grouped": ("neural", detect_grouped),
    "llm.grouped": ("llm", adjudicate_grouped),
    "analysis.group_trial": ("analysis", prepare_grouped_trial),
    'semantic.group_trial': ('semantic', prepare_grouped_trial),
    'models.import': ('neural', import_models),
    'models.onnx_export': ('neural', export_onnx_model),
    'models.horizon_onnx_validate': ('neural', validate_horizon_onnx),
    "analysis.analyze": ("analysis", analyze_message),
    "neural.infer": ("neural", infer_optional),
    "ml.infer": ("ml", infer_optional),
    "llm.probe": ("llm", probe_llm),
    "maintenance.gc": ("maintenance", collect_garbage),
    "semantic.reindex": ("semantic", reindex_semantic),
    "semantic.detect": ("semantic", detect_semantic),
    "semantic.search": ("semantic", search_semantic),
    "visual.detect": ("semantic", detect_visual),
    "visual.reference": ("semantic", index_visual_reference),
    "visual.index": ("semantic", index_visual_archive),
    "visual.search": ("semantic", search_visual),
    "training.model": ("training", train_model),
    "training.neural": ("neural_training", train_model),
    "maintenance.retention": ("maintenance", cleanup_retention),
    "maintenance.mail_threads": ("maintenance", index_mail_threads),
    "maintenance.communications": ("maintenance", index_communications),
    "maintenance.ueba": ("maintenance", process_ueba),
    "maintenance.directory_sync": ("maintenance", sync_directory_sources),
    "maintenance.directory_operation": ("maintenance", directory_operation),
    TECHNICAL_RETENTION_KIND: ("maintenance", cleanup_technical_retention),
    "ingestion.bundle": ("ingestion", expand_bundle),
    "detection.detect": ("detection", detect_message),
    "ocr.complete": ("ocr", complete_ocr),
    "ocr.deep": ("ocr_deep", complete_ocr),
    "extraction.extract": ("extraction", extract_message),
    "ingestion.parse": ("ingestion", parse_message),
    "policy.evaluate": ("policy", evaluate_policy),
    "policy.reevaluate_batch": ("policy", reevaluate_batch),
    "notifications.deliver": ("notifications", deliver_notification),
    "notifications.test_email": ("notifications", test_email_notification),
    "maintenance.resources": ("maintenance", sample_resources),
    "maintenance.recover": ("maintenance", recover_deliveries),
}
