"""No model imports/loads in HTTP: configured != tested or worker-ready."""

from django.utils import timezone

from pipeline.inference import enabled
from pipeline.models import WorkItem
from pipeline.resources import service_state
from records.models import CategoryRule, Metric, Setting


def horizon_status(flags):
    from app.horizon import MODEL

    configured = flags.get("horizon", False)
    gate = enabled("horizon")
    count = CategoryRule.objects.filter(
        kind="horizon", enabled=True, category__active=True, deleted_at__isnull=True
    ).count()
    sample = (
        Metric.objects.filter(service="neural", values__has_key="sample_at")
        .order_by("-created_at", "-pk")
        .first()
    )
    worker = service_state(sample, timezone.now())
    latest = WorkItem.objects.filter(kind__in=("analysis.grouped", "neural.grouped", "llm.grouped"),
                                     output__has_key="horizon").order_by("-created_at", "-pk").first()
    tested = bool(latest and latest.status == "DONE" and latest.output.get("horizon") == "OK")
    # Web and worker have different filesystems: only worker results are evidence.
    local_files = None
    options = Setting.objects.filter(pk="horizon_detection").first()
    config = options.value if options else {}
    device = config.get("device", "cpu")
    validation_job = WorkItem.objects.filter(kind="models.horizon_onnx_validate").order_by("-created_at").first()
    label = (
        "Отключён"
        if not configured or not gate
        else "Нет включённых правил"
        if not count
        else "Worker не подтверждён"
        if worker not in {"ready", "running"}
        else "Последний анализ успешен (не гарантия текущей доступности)"
        if tested
        else "Модель не проверена успешным анализом"
    )
    from records.onnx_models import technically_ready
    from records.onnx_horizon import selection_warnings
    return dict(
        onnx_ready=technically_ready(config.get("onnx_validation", {})),
        onnx_warnings=selection_warnings(config),
        label=label,
        configured=configured,
        gate=gate,
        rules=count,
        worker=worker,
        tested=tested,
        local_files=local_files,
        model=MODEL,
        last_job=latest.status if latest else "Нет заданий",
        device=device,
        backend=config.get("backend", "pytorch"),
        onnx_validation=config.get("onnx_validation", {}),
        onnx_job=validation_job,
        error="GPU/Horizon недоступен или анализ неполный; проверьте worker и выберите CPU" if latest and latest.output.get("horizon") == "PARTIAL" else "",
    )
