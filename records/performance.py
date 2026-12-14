"""Admin-only deployment settings. The web process never controls Docker."""
import os
import re
import time
from uuid import uuid4

from django import forms
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_GET

from records.models import Audit, Setting
from records.operations import admin_access


KEYS = ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB",
        "MICE_PARSER_MEMORY", "MICE_PARSER_CPUS", "MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")
MEMORY_KEYS = ("MICE_PARSER_MEMORY", "MICE_ANALYSIS_MEMORY")
RESOURCE_KEYS = MEMORY_KEYS + ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS")
MIB = 1024**2
RESERVE_MIB = 1024


def memory_mib(value, default):
    match = re.fullmatch(r"([0-9]+)([kmg]?(?:i?b)?)", str(value).strip().lower())
    if not match:
        return default
    number, unit = int(match[1]), match[2]
    factor = {"k": 1024, "m": MIB, "g": 1024*MIB}.get(unit[:1], 1)
    return (number * factor + MIB - 1) // MIB


def cpu_value(value, default):
    try:
        number = float(value)
        return number if 0.25 <= number <= 64 else default
    except (ValueError, TypeError):
        return default



class PerformanceForm(forms.Form):
    MICE_UNIFIED_ANALYSIS_ENABLED = forms.BooleanField(required=False, label="Единый конвейер анализа",
        help_text="Включено: разбор письма, извлечение текста вложений, OCR и детерминированные проверки выполняются одним заданием анализа. Выключено: эти этапы выполняют отдельные очереди. Нейросети и политики остаются отдельными этапами.")
    MICE_ANALYSIS_CONCURRENCY = forms.IntegerField(min_value=1, max_value=32, label="Одновременных заданий анализа",
        help_text="Сколько писем может обрабатываться одновременно в едином конвейере. Больше заданий — больше потребление памяти и CPU.")
    MICE_PARSER_CONCURRENCY = forms.IntegerField(min_value=1, max_value=32, label="Одновременных изолированных обработчиков",
        help_text="Лимит параллельной обработки в контейнере parser.")
    MICE_SANDBOX_ADDRESS_LIMIT_MIB = forms.IntegerField(min_value=512, max_value=8192,
                                                       label="Лимит адресного пространства обработчика, МиБ",
        help_text="Лимит виртуальной памяти одного изолированного процесса; это не размер фактически занятой ОЗУ.")

    MICE_PARSER_MEMORY = forms.IntegerField(min_value=2048, max_value=262144,
        label="Память контейнера parser, МиБ", help_text="Общий cgroup-лимит, включая песочницы и служебные процессы.")
    MICE_PARSER_CPUS = forms.DecimalField(min_value=0.25, max_value=64, max_digits=4, decimal_places=2,
        label="CPU контейнера parser, ядер")
    MICE_ANALYSIS_MEMORY = forms.IntegerField(min_value=512, max_value=262144,
        label="Память контейнера analysis, МиБ", help_text="Память воркеров, передачи сообщений и результатов.")
    MICE_ANALYSIS_CPUS = forms.DecimalField(min_value=0.25, max_value=64, max_digits=4, decimal_places=2,
        label="CPU контейнера analysis, ядер")

    def __init__(self, *args, host=None, **kwargs):
        self.host = host or {}
        super().__init__(*args, **kwargs)

    def clean(self):
        values = super().clean()
        for key in ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS"):
            if key in values:
                values[key] = float(values[key])  # JSON-safe, bounded fractional CPU quota.
        if values.get("MICE_UNIFIED_ANALYSIS_ENABLED") and all(k in values for k in KEYS):
            if values["MICE_ANALYSIS_CONCURRENCY"] > values["MICE_PARSER_CONCURRENCY"]:
                self.add_error("MICE_ANALYSIS_CONCURRENCY", "Число заданий не должно превышать число sandbox.")
            required = values["MICE_PARSER_CONCURRENCY"] * values["MICE_SANDBOX_ADDRESS_LIMIT_MIB"] + RESERVE_MIB
            if required > values["MICE_PARSER_MEMORY"]:
                self.add_error("MICE_PARSER_MEMORY",
                    f"Расчётный бюджет parser: минимум {required} МиБ (включая резерв {RESERVE_MIB} МиБ).")
        total = self.host.get("memory_mib")
        if type(total) is int and all(k in values for k in MEMORY_KEYS):
            if sum(values[k] for k in MEMORY_KEYS) > total - 2048:
                self.add_error("MICE_PARSER_MEMORY", "Оставьте не менее 2048 МиБ хоста для остальных сервисов. Это минимальный резерв, не гарантия отсутствия OOM.")
        cpus = self.host.get("cpus")
        if type(cpus) is int and cpus > 0:
            for key in ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS"):
                if key in values and values[key] > cpus:
                    self.add_error(key, "Лимит CPU превышает число CPU Docker-хоста.")
        return values


def declared():
    return {
        "MICE_UNIFIED_ANALYSIS_ENABLED": settings.MICE_UNIFIED_ANALYSIS_ENABLED,
        "MICE_ANALYSIS_CONCURRENCY": int(os.environ.get("MICE_ANALYSIS_CONCURRENCY", "2")),
        "MICE_PARSER_CONCURRENCY": int(os.environ.get("MICE_PARSER_CONCURRENCY", "2")),
        "MICE_SANDBOX_ADDRESS_LIMIT_MIB": int(os.environ.get("MICE_SANDBOX_ADDRESS_LIMIT_MIB", "1024")),
        "MICE_PARSER_MEMORY": memory_mib(os.environ.get("MICE_PARSER_MEMORY", "3g"), 3072),
        "MICE_PARSER_CPUS": cpu_value(os.environ.get("MICE_PARSER_CPUS", "2"), 2),
        "MICE_ANALYSIS_MEMORY": memory_mib(os.environ.get("MICE_ANALYSIS_MEMORY", "1g"), 1024),
        "MICE_ANALYSIS_CPUS": cpu_value(os.environ.get("MICE_ANALYSIS_CPUS", "1"), 1),
    }


def setting_value(key):
    row = Setting.objects.filter(pk=key).first()
    return row.value if row and isinstance(row.value, dict) else {}


def host_available():
    stamp = setting_value("performance_host").get("at")
    return type(stamp) in (int, float) and 0 <= time.time() - stamp <= 180


def env_text(values):
    return "\n".join(f"{key}={str(values[key]).lower()}{'m' if key in MEMORY_KEYS else ''}" for key in KEYS) + "\n"


@require_http_methods(["GET", "POST"])
def performance(request):
    error = admin_access(request)
    if error is not None:
        return error
    effective = declared()
    saved = Setting.objects.filter(pk="performance_deployment").first()
    initial = {**effective, **(saved.value if saved and isinstance(saved.value, dict) else {})}
    host = setting_value("performance_host") if host_available() else {}
    form = PerformanceForm(request.POST if request.method == "POST" else None, initial=initial, host=host)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            task, _ = Setting.objects.select_for_update().get_or_create(pk="performance_apply", defaults={"value": {}})
            action = request.POST.get("action", "save")
            if task.value.get("state") in {"queued", "applying"}:
                form.add_error(None, "Дождитесь завершения применения настроек.")
            elif action not in {"save", "stage", "apply"}:
                form.add_error(None, "Неизвестное действие.")
            elif action == "apply" and not host_available():
                form.add_error(None, "Автоматическое применение на хосте не подключено.")
            else:
                Setting.objects.update_or_create(pk="performance_deployment", defaults={"value": form.cleaned_data})
                Audit.objects.create(actor=request.user.pk, action="performance_deployment_update",
                                     target="performance_deployment", details=form.cleaned_data)
                if action in {"stage", "apply"}:
                    task.value = {"id": uuid4().hex, "state": "queued", "mode": action, "values": form.cleaned_data}
                    task.save(update_fields=["value"])
                    Audit.objects.create(actor=request.user.pk, action="performance_apply_requested",
                                         target="performance_deployment", details=form.cleaned_data)
                return redirect("performance-page")
    if request.method == "GET" and request.GET.get("download") == "env":
        checked = PerformanceForm(initial, host=host)
        if checked.is_valid():
            response = HttpResponse(env_text(checked.cleaned_data), content_type="text/plain; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="mice-performance.env"'
            return response
    application = setting_value("performance_apply")
    actual = host.get("actual", {})
    actual_mismatch = any(
        name in actual and (actual[name].get("memory_mib") != initial[memory]
                            or actual[name].get("cpus") != initial[cpu])
        for name, memory, cpu in (("parser", "MICE_PARSER_MEMORY", "MICE_PARSER_CPUS"),
                                  ("analysis", "MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")))
    pending = actual_mismatch or any(initial[key] != effective[key] for key in KEYS)
    return render(request, "records/performance.html", {
        "host_available": host_available(), "host": host, "application": application,
        "parser_budget": initial["MICE_PARSER_CONCURRENCY"] * initial["MICE_SANDBOX_ADDRESS_LIMIT_MIB"] + RESERVE_MIB,
        "resource_warning": bool(host.get("memory_mib") and sum(initial[k] for k in MEMORY_KEYS) > host["memory_mib"] * .7),
        "applying": application.get("state") in {"queued", "applying"},
        "form": form, "declared_env": env_text(effective), "desired_env": env_text(initial),
        "pending": pending,
        "staged_current": application.get("state") == "staged" and application.get("values") == initial,
    }, status=400 if form.is_bound else 200)

@require_GET
def appearance(request):
    error = admin_access(request)
    if error is not None:
        return error
    saved = Setting.objects.filter(pk="ui:" + request.user.pk).first()
    value = saved.value if saved and isinstance(saved.value, dict) else {}
    scales = (90, 100, 110, 120, 130)
    scale = value.get("font_scale", 100)
    return render(request, "records/appearance.html", {
        "font_scales": scales, "font_scale": scale if scale in scales else 100,
    })
