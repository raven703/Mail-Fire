"""Bounded service resource history and operator-friendly presentation data."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from django.db.models import F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from pipeline.resources import SERVICES, service_state
from records.models import Metric

STATE_LABELS = {
    "missing": "Нет замеров",
    "stale": "Замеры устарели",
    "ready": "Доступен",
    "running": "Поступают замеры",
    "degraded": "Проверка доступности не прошла",
    "completed": "Завершён",
}

# The group is an operator-facing category, not an independent health check.
RESOURCE_GROUPS = (
    ("infrastructure", "Инфраструктура", ("db", "rabbitmq", "workspace-cache", "web", "frontend", "smtp", "publisher")),
    ("mail", "Обработка писем", ("ingestion", "analysis", "detection", "policy", "notifications", "directory-import")),
    ("documents", "Документы и OCR", ("parser", "ocr-parser", "converter", "extraction", "ocr", "ocr-surya", "ocr-surya-gateway")),
    ("models", "Модели и обучение", ("ml", "llm", "semantic", "neural", "training", "neural-training")),
    ("service", "Служебные процессы", ("beat", "maintenance", "migrate")),
)
SERVICE_LABELS = {
    "db": "База данных", "rabbitmq": "Очередь сообщений", "workspace-cache": "Redis — кеш интерфейса", "web": "Веб-приложение",
    "frontend": "Интерфейс", "smtp": "Приём почты", "publisher": "Публикация заданий",
    "ingestion": "Загрузка писем", "analysis": "Анализ писем",
    "detection": "Детекторы", "policy": "Применение политик",
    "notifications": "Уведомления", "directory-import": "Импорт справочника",
    "parser": "Разбор документов", "ocr-parser": "OCR-разбор",
    "converter": "Конвертация файлов", "extraction": "Извлечение данных",
    "ocr": "Распознавание текста", "ml": "ML-классификация",
    "llm": "LLM-анализ", "semantic": "Семантический анализ",
    "neural": "Нейросетевой анализ", "training": "Обучение моделей",
    "neural-training": "Обучение нейросетей", "beat": "Планировщик",
    "maintenance": "Обслуживание", "migrate": "Миграции БД",
    "ocr-surya": "Surya OCR", "ocr-surya-gateway": "Шлюз Surya",
}
GROUP_BY_SERVICE = {service: key for key, _, members in RESOURCE_GROUPS for service in members}


def latest_resource_samples():
    return Metric.objects.filter(service__in=SERVICES, values__has_key="sample_at").order_by(
        "service", "-created_at", "-pk",
    ).distinct("service")


def service_series(now=None):
    now = now or timezone.now()
    samples = Metric.objects.filter(service__in=SERVICES, values__has_key="sample_at").annotate(
        row_number=Window(RowNumber(), partition_by=[F("service")], order_by=[F("created_at").desc(), F("pk").desc()]),
    ).filter(row_number__lte=20).order_by("-created_at", "-pk")
    return resource_history(samples, now=now, expected=SERVICES)


def _percent(used, total):
    return round(used / total * 100, 1) if isinstance(total, (int, float)) and total > 0 and isinstance(used, (int, float)) else None


def _load_warning(rows):
    """Warn only after two consecutive samples near a known limit, not a short spike."""
    if len(rows) < 2:
        return False
    for row in rows[:2]:
        cpu = row["cpu"]
        if not (row["cpu_cores"] and cpu is not None and cpu >= 85):
            break
    else:
        return True
    for row in rows[:2]:
        if not (row["ram_percent"] is not None and row["ram_percent"] >= 85):
            break
    else:
        return True
    for row in rows[:2]:
        if not (row["disk_percent"] is not None and row["disk_percent"] >= 90):
            break
    else:
        return True
    return False


def _oom_level(row, now):
    """Distinguish a recent observed event from the lifetime counters."""
    if not row:
        return "none", ""
    last = row["oom_last_at"]
    observed = last or any(row[key] for key in ("oom", "oom_kill", "oom_observed", "oom_kill_observed"))
    if not observed:
        return "none", ""
    if last is None:
        return "history", "События OOM были зафиксированы, время последнего обнаружения неизвестно."
    # Resource probes report UTC epoch timestamps. Django may use a naive UTC clock.
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    age = now - last
    if age < timedelta(hours=1):
        return "critical", "События OOM обнаружены менее часа назад; контейнер может продолжать работу."
    if age < timedelta(days=1):
        return "warning", "События OOM обнаружены в последние сутки; контейнер может продолжать работу."
    return "history", "Последнее обнаружение OOM было не менее суток назад."


def resource_history(samples, *, now=None, expected=()):
    groups = defaultdict(list)
    latest = {}
    for sample in samples:
        values = sample.values
        total = values.get("ram_total")
        used = values.get("ram_used")
        disk_total, disk_used = values.get("disk_total"), values.get("disk_used")
        latest.setdefault(sample.service, sample)
        groups[sample.service].append({
            "created_at": sample.created_at,
            "cpu": values.get("cpu_percent"), "cpu_cores": values.get("cpu_cores"),
            "ram_percent": _percent(used, total), "ram_used": used, "ram_total": total,
            "disk_free": values.get("disk_free"), "disk_total": disk_total,
            "disk_percent": _percent(disk_used, disk_total),
            "swap_used": values.get("swap_used"), "gpu": values.get("gpu") or [],
            "pids_used": values.get("pids_used"), "pids_limit": values.get("pids_limit"),
            "scope": values.get("scope", "unknown"),
            "instance": values.get("instance", "—"), "ram_peak": values.get("ram_peak"),
            "cpu_bar": min(100, max(0, values.get("cpu_percent") or 0)),
            "ram_bar": min(100, max(0, _percent(used, total) or 0)),
            "oom": values.get("oom"), "oom_kill": values.get("oom_kill"),
            "oom_observed": values.get("oom_observed"), "oom_kill_observed": values.get("oom_kill_observed"),
            "oom_last_at": datetime.fromtimestamp(max(values.get("oom_last_at") or 0,
                values.get("oom_kill_last_at") or 0), UTC) if
                (values.get("oom_last_at") or values.get("oom_kill_last_at")) else None,
        })
    result = []
    clock = now or timezone.now()
    for service in sorted(set(groups) | set(expected)):
        rows = groups[service][:20]
        oom_level, oom_reason = _oom_level(rows[0] if rows else None, clock)
        oom_warning = oom_level in ("critical", "warning")
        state = service_state(latest.get(service), now) if now else "running"
        load_warning = state in ("running", "ready") and _load_warning(rows)
        severity = ("unavailable" if state in ("missing", "stale") else
                    "warning" if oom_warning or state == "degraded" or load_warning else
                    "neutral" if state == "completed" else "ok")
        reason = ("Нет свежих данных мониторинга; состояние сервиса неизвестно." if state in ("missing", "stale") else
                  "Сервис сообщил о проблеме; проверьте его доступность." if state == "degraded" else
                  "Высокая нагрузка на двух последних замерах." if load_warning else
                  oom_reason if oom_warning else "")
        result.append({
            "service": service, "name": SERVICE_LABELS.get(service, service),
            "group": GROUP_BY_SERVICE.get(service, "service"),
            "state": state, "label": STATE_LABELS[state], "severity": severity, "reason": reason,
            "oom_warning": oom_warning, "oom_level": oom_level, "oom_reason": oom_reason,
            "latest": rows[0] if rows else None,
            "current": rows[0] if rows and state in ("ready", "running", "degraded") else None,
            "rows": rows, "series": list(reversed(rows)),
        })
    return result


def resource_overview(services):
    """Never sum per-container RAM, CPU or filesystem sizes into a fake host total."""
    counters = {
        "total": len(services),
        "measured": sum(s["severity"] in ("ok", "warning") for s in services),
        "warnings": sum(s["severity"] == "warning" for s in services),
        "unknown": sum(s["severity"] == "unavailable" for s in services),
        "completed": sum(s["severity"] == "neutral" for s in services),
    }
    groups = []
    for key, title, _ in RESOURCE_GROUPS:
        members = [s for s in services if s["group"] == key]
        if members:
            groups.append({"key": key, "title": title, "services": members,
                           "warnings": sum(s["severity"] == "warning" for s in members),
                           "unknown": sum(s["severity"] == "unavailable" for s in members)})
    return {"counts": counters, "groups": groups,
            "services": sorted(services, key=lambda service: service["service"])}
