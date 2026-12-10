"""Admin-only deployment settings. The web process never controls Docker."""
import os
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
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB")


class PerformanceForm(forms.Form):
    MICE_UNIFIED_ANALYSIS_ENABLED = forms.BooleanField(required=False, label="Единый конвейер анализа",
        help_text="Включено: разбор письма, извлечение текста вложений, OCR и детерминированные проверки выполняются одним заданием анализа. Выключено: эти этапы выполняют отдельные очереди. Нейросети и политики остаются отдельными этапами.")
    MICE_ANALYSIS_CONCURRENCY = forms.IntegerField(min_value=1, max_value=32, label="Одновременных заданий анализа",
        help_text="Сколько писем может обрабатываться одновременно в едином конвейере. Больше заданий — больше потребление памяти и CPU.")
    MICE_PARSER_CONCURRENCY = forms.IntegerField(min_value=1, max_value=32, label="Одновременных изолированных обработчиков",
        help_text="Лимит параллельной обработки в контейнере parser.")
    MICE_SANDBOX_ADDRESS_LIMIT_MIB = forms.IntegerField(min_value=512, max_value=2048,
                                                       label="Лимит адресного пространства обработчика, МиБ",
        help_text="Лимит виртуальной памяти одного изолированного процесса; это не размер фактически занятой ОЗУ.")

    def clean(self):
        values = super().clean()
        if values.get("MICE_UNIFIED_ANALYSIS_ENABLED") and all(k in values for k in KEYS):
            if values["MICE_ANALYSIS_CONCURRENCY"] > values["MICE_PARSER_CONCURRENCY"]:
                self.add_error("MICE_ANALYSIS_CONCURRENCY", "Число заданий не должно превышать число sandbox.")
            if values["MICE_PARSER_CONCURRENCY"] * values["MICE_SANDBOX_ADDRESS_LIMIT_MIB"] > 2048:
                self.add_error("MICE_SANDBOX_ADDRESS_LIMIT_MIB",
                               "Для штатного parser 3 ГиБ оставьте не менее 1 ГиБ для broker и helpers.")
        return values


def declared():
    return {
        "MICE_UNIFIED_ANALYSIS_ENABLED": settings.MICE_UNIFIED_ANALYSIS_ENABLED,
        "MICE_ANALYSIS_CONCURRENCY": int(os.environ.get("MICE_ANALYSIS_CONCURRENCY", "2")),
        "MICE_PARSER_CONCURRENCY": int(os.environ.get("MICE_PARSER_CONCURRENCY", "2")),
        "MICE_SANDBOX_ADDRESS_LIMIT_MIB": int(os.environ.get("MICE_SANDBOX_ADDRESS_LIMIT_MIB", "1024")),
    }


def setting_value(key):
    row = Setting.objects.filter(pk=key).first()
    return row.value if row and isinstance(row.value, dict) else {}


def host_available():
    stamp = setting_value("performance_host").get("at")
    return type(stamp) in (int, float) and 0 <= time.time() - stamp <= 180


def env_text(values):
    return "\n".join(f"{key}={str(values[key]).lower()}" for key in KEYS) + "\n"


@require_http_methods(["GET", "POST"])
def performance(request):
    error = admin_access(request)
    if error is not None:
        return error
    effective = declared()
    saved = Setting.objects.filter(pk="performance_deployment").first()
    initial = {**effective, **(saved.value if saved and isinstance(saved.value, dict) else {})}
    form = PerformanceForm(request.POST if request.method == "POST" else None, initial=initial)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            task, _ = Setting.objects.select_for_update().get_or_create(pk="performance_apply", defaults={"value": {}})
            action = request.POST.get("action", "save")
            if task.value.get("state") in {"queued", "applying"}:
                form.add_error(None, "Дождитесь завершения применения настроек.")
            elif action not in {"save", "apply"}:
                form.add_error(None, "Неизвестное действие.")
            elif action == "apply" and not host_available():
                form.add_error(None, "Автоматическое применение на хосте не подключено.")
            else:
                Setting.objects.update_or_create(pk="performance_deployment", defaults={"value": form.cleaned_data})
                Audit.objects.create(actor=request.user.pk, action="performance_deployment_update",
                                     target="performance_deployment", details=form.cleaned_data)
                if action == "apply":
                    task.value = {"id": uuid4().hex, "state": "queued", "values": form.cleaned_data}
                    task.save(update_fields=["value"])
                    Audit.objects.create(actor=request.user.pk, action="performance_apply_requested",
                                         target="performance_deployment", details=form.cleaned_data)
                return redirect("performance-page")
    if request.method == "GET" and request.GET.get("download") == "env":
        checked = PerformanceForm(initial)
        if checked.is_valid():
            response = HttpResponse(env_text(checked.cleaned_data), content_type="text/plain; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="mice-performance.env"'
            return response
    application = setting_value("performance_apply")
    return render(request, "records/performance.html", {
        "host_available": host_available(), "application": application,
        "applying": application.get("state") in {"queued", "applying"},
        "form": form, "declared_env": env_text(effective), "desired_env": env_text(initial),
        "pending": any(initial[key] != effective[key] for key in KEYS),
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
