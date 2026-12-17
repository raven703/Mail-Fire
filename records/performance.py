"""Admin-only deployment settings. The web process never controls Docker."""
import os
import re
import time

from django import forms
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from pipeline.resource_history import latest_resource_samples, resource_history
from django.views.decorators.http import require_http_methods, require_GET

from records.models import Audit, Setting
from records.operations import admin_access
from records import performance_files


CORE_KEYS = ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB",
        "MICE_PARSER_MEMORY", "MICE_PARSER_CPUS", "MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")
CORE_MEMORY_KEYS = ("MICE_PARSER_MEMORY", "MICE_ANALYSIS_MEMORY")
EXTRA_RESOURCES = {
    "neural": ("MICE_NEURAL_MEMORY", "MICE_NEURAL_CPUS"),
    "ocr-parser": ("MICE_OCR_PARSER_MEMORY", "MICE_OCR_PARSER_CPUS"),
    "ocr-surya": ("MICE_SURYA_MEMORY", "MICE_SURYA_CPUS"),
    "semantic": ("MICE_SEMANTIC_MEMORY", "MICE_SEMANTIC_CPUS"),
    "ml": ("MICE_ML_MEMORY", "MICE_ML_CPUS"),
}
TUNING_LIMITS = {
    "MICE_NEURAL_CONCURRENCY": (1, 4),
    "MICE_NEURAL_THREADS": (0, 32),
    "MICE_NEURAL_INTEROP_THREADS": (0, 32),
    "MICE_OCR_PARSER_CONCURRENCY": (1, 32),
    "MICE_SURYA_CONCURRENCY": (1, 4),
    "MICE_SURYA_GATEWAY_CONCURRENCY": (1, 3),
    "MICE_OCR_QUEUE_SIZE": (0, 16),
    "MICE_OCR_SLOT_WAIT_SECONDS": (0, 30),
}
KEYS = CORE_KEYS + tuple(k for pair in EXTRA_RESOURCES.values() for k in pair) + tuple(TUNING_LIMITS)
MEMORY_KEYS = CORE_MEMORY_KEYS + tuple(pair[0] for pair in EXTRA_RESOURCES.values())
CPU_KEYS = ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS") + tuple(pair[1] for pair in EXTRA_RESOURCES.values())
RESOURCE_KEYS = MEMORY_KEYS + CPU_KEYS
RESOURCE_SERVICES = {"parser": ("MICE_PARSER_MEMORY", "MICE_PARSER_CPUS"),
                     "analysis": ("MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS"),
                     **EXTRA_RESOURCES,
                     "neural-training": EXTRA_RESOURCES["neural"]}
MIB = 1024**2
RESERVE_MIB = 1024

# Presentation only: one field in exactly one group. The allowlist,
# validation and exchange format remain independent of the UI layout.
PERFORMANCE_GROUPS = (
    ("analysis", "Конвейер анализа писем", "analysis",
     "Управляет одновременной обработкой писем и передачей результатов между этапами.",
     ("analysis",), ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
                     "MICE_ANALYSIS_CPUS", "MICE_ANALYSIS_MEMORY")),
    ("parser", "Разбор писем и вложений", "parser",
     "Извлекает текст и выполняет проверки в изолированных процессах. Это не OCR.",
     ("parser",), ("MICE_PARSER_CONCURRENCY", "MICE_PARSER_CPUS", "MICE_PARSER_MEMORY",
                   "MICE_SANDBOX_ADDRESS_LIMIT_MIB")),
    ("neural", "Нейросетевые модели", "neural / neural-training",
     "Инференс RuBERT, SetFit и Horizon. Лимиты CPU и ОЗУ также используются контейнером neural-training, но число заданий и потоки относятся к neural.",
     ("neural", "neural-training"), ("MICE_NEURAL_CONCURRENCY", "MICE_NEURAL_CPUS",
                    "MICE_NEURAL_MEMORY", "MICE_NEURAL_THREADS", "MICE_NEURAL_INTEROP_THREADS")),
    ("ocr-parser", "Распознавание текста", "ocr-parser",
     "Распознаёт текст в изображениях и сканах через RapidOCR или Tesseract.",
     ("ocr-parser",), ("MICE_OCR_PARSER_CONCURRENCY", "MICE_OCR_PARSER_CPUS",
                       "MICE_OCR_PARSER_MEMORY")),
    ("ocr-surya", "Распознавание текста Surya", "ocr-surya",
     "Отдельный вычислительный сервис OCR Surya. Эти настройки не включают отключённый сервис.",
     ("ocr-surya",), ("MICE_SURYA_CONCURRENCY", "MICE_SURYA_CPUS", "MICE_SURYA_MEMORY")),
    ("ocr-gateway", "Шлюз запросов Surya", "ocr-surya-gateway",
     "Передаёт запросы в Surya, сам текст не распознаёт. Ограничение запросов защищает память шлюза: он буферизует тела запросов и ответов до 70 МиБ.",
     (), ("MICE_SURYA_GATEWAY_CONCURRENCY",)),
    ("ocr-queue", "Очереди распознавания", "ocr-parser / ocr-surya",
     "Общие значения для двух OCR-сервисов; каждый имеет собственную очередь. Это не очередь писем.",
     (), ("MICE_OCR_QUEUE_SIZE", "MICE_OCR_SLOT_WAIT_SECONDS")),
    ("semantic", "Семантический анализ", "semantic",
     "Ресурсы сервиса семантического сопоставления текста.",
     ("semantic",), ("MICE_SEMANTIC_CPUS", "MICE_SEMANTIC_MEMORY")),
    ("ml", "Классические ML-модели", "ml",
     "Ресурсы отдельного сервиса машинного обучения, в том числе TF-IDF. Нейросети настраиваются выше.",
     ("ml",), ("MICE_ML_CPUS", "MICE_ML_MEMORY")),
)

PERFORMANCE_SECTIONS = (
    ("mail", "Обработка писем", ("analysis", "parser")),
    ("learning", "Машинное обучение", ("neural", "ml", "semantic")),
    ("ocr", "Распознавание текста (OCR)", ("ocr-parser", "ocr-surya", "ocr-gateway", "ocr-queue")),
)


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
        help_text="Максимум одновременно выполняемых запросов к parser в едином конвейере. Изолированные процессы создаются по мере поступления работы.")
    MICE_SANDBOX_ADDRESS_LIMIT_MIB = forms.IntegerField(min_value=512, max_value=8192,
                                                       label="Лимит адресного пространства обработчика, МиБ",
        help_text="Верхняя граница виртуальной памяти отдельного процесса, не фактическая ОЗУ. Для единого конвейера действует расчёт: число обработчиков × этот лимит + 1024 МиБ.")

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
        for name, (memory, cpu) in EXTRA_RESOURCES.items():
            label = "neural / neural-training" if name == "neural" else name
            self.fields[memory] = forms.IntegerField(required=False, min_value=512, max_value=262144,
                label=f"Память контейнера {label}, МиБ",
                help_text="Оставьте оба поля пустыми, чтобы не менять лимиты.")
            self.fields[cpu] = forms.DecimalField(required=False, min_value=0.25, max_value=64,
                max_digits=4, decimal_places=2, label=f"CPU контейнера {label}, ядер")

        self.fields["MICE_NEURAL_CONCURRENCY"] = forms.IntegerField(required=False, min_value=1, max_value=4,
            label="Одновременных нейросетевых заданий", help_text="Число рабочих процессов Celery. Каждый может загрузить собственную копию моделей; с ростом числа процессов увеличивается расход ОЗУ. По умолчанию: 1.")
        self.fields["MICE_NEURAL_THREADS"] = forms.IntegerField(required=False, min_value=0, max_value=32,
            label="Потоков вычислений на процесс (intra-op)", help_text="Потоки для одной вычислительной операции. 0 — штатные настройки движка (ONNX FP32: 2; PyTorch: собственное значение). По умолчанию: 0.")
        self.fields["MICE_NEURAL_INTEROP_THREADS"] = forms.IntegerField(required=False, min_value=0, max_value=32,
            label="Потоков между операциями (inter-op)",
            help_text="Параллельное выполнение независимых операций внутри модели. 0 — штатные настройки движка (ONNX FP32: 1; PyTorch: собственное значение). По умолчанию: 0.")
        self.fields["MICE_OCR_PARSER_CONCURRENCY"] = forms.IntegerField(required=False, min_value=1, max_value=32,
            label="Одновременных заданий OCR", help_text="Сколько запросов OCR может выполняться параллельно в ocr-parser. Обработчики создаются по требованию. По умолчанию: 1.")
        self.fields["MICE_SURYA_CONCURRENCY"] = forms.IntegerField(required=False, min_value=1, max_value=4,
            label="Одновременных заданий Surya", help_text="Число параллельных запросов к вычислительному сервису Surya, не число потоков CPU. По умолчанию: 1.")
        self.fields["MICE_SURYA_GATEWAY_CONCURRENCY"] = forms.IntegerField(required=False, min_value=1, max_value=3,
            label="Одновременных запросов через шлюз", help_text="Число одновременно передаваемых запросов. Это независимый программный предел; он не задаёт число вычислительных обработчиков Surya. По умолчанию: 2.")
        self.fields["MICE_OCR_QUEUE_SIZE"] = forms.IntegerField(required=False, min_value=0, max_value=16,
            label="Максимум ожидающих OCR-запросов (на сервис)", help_text="Дополнительные места ожидания сверх выполняемых заданий. 0 — без очереди; при заполнении новый запрос отклоняется для повторной обработки. По умолчанию: 3.")
        self.fields["MICE_OCR_SLOT_WAIT_SECONDS"] = forms.IntegerField(required=False, min_value=0, max_value=30,
            label="Ожидание свободного OCR-обработчика, сек.", help_text="Время ожидания свободного места выполнения, а не тайм-аут распознавания. 0 — не ждать. По умолчанию: 5.")

        # Repeated resource labels are clear inside the service group.
        for key in CPU_KEYS:
            self.fields[key].label = "Лимит CPU, логических процессоров"
            self.fields[key].help_text = "Суммарная квота контейнера; дробные значения допустимы. Не резервирует отдельные ядра."
        for key in MEMORY_KEYS:
            self.fields[key].label = "Лимит ОЗУ контейнера, МиБ"
            self.fields[key].help_text = "Общий верхний предел памяти контейнера, не резервирование памяти. 1024 МиБ = 1 ГиБ."

    def service_groups(self, actual=None):
        actual = actual or {}
        return [
            {"id": key, "title": title, "service": service, "description": description,
             "fields": [self[name] for name in names],
             "actual": [(name, actual[name]) for name in services if name in actual]}
            for key, title, service, description, services, names in PERFORMANCE_GROUPS
        ]

    def service_sections(self, actual=None):
        groups = {group["id"]: group for group in self.service_groups(actual)}
        return [
            {"id": key, "title": title, "groups": [groups[name] for name in names]}
            for key, title, names in PERFORMANCE_SECTIONS
        ]

    def clean(self):
        values = super().clean()
        for key in TUNING_LIMITS:
            if values.get(key) is None:
                values.pop(key, None)
        for memory, cpu in EXTRA_RESOURCES.values():
            if memory not in values or cpu not in values:
                continue
            if (values[memory] is None) != (values[cpu] is None):
                self.add_error(cpu if values[cpu] is None else memory, "Укажите оба лимита или оставьте оба поля пустыми.")
            elif values[memory] is None:
                values.pop(memory)
                values.pop(cpu)
        for key in CPU_KEYS:
            if values.get(key) is not None:
                values[key] = float(values[key])  # JSON-safe, bounded fractional CPU quota.
        if values.get("MICE_UNIFIED_ANALYSIS_ENABLED") and all(k in values for k in CORE_KEYS):
            if values["MICE_ANALYSIS_CONCURRENCY"] > values["MICE_PARSER_CONCURRENCY"]:
                self.add_error("MICE_ANALYSIS_CONCURRENCY", "Число заданий не должно превышать число sandbox.")
            required = values["MICE_PARSER_CONCURRENCY"] * values["MICE_SANDBOX_ADDRESS_LIMIT_MIB"] + RESERVE_MIB
            if required > values["MICE_PARSER_MEMORY"]:
                self.add_error("MICE_PARSER_MEMORY",
                    f"Расчётный бюджет parser: минимум {required} МиБ (включая резерв {RESERVE_MIB} МиБ).")
        total = self.host.get("memory_mib")
        if type(total) is int and all(k in values for k in CORE_MEMORY_KEYS):
            if sum(values[k] for k in CORE_MEMORY_KEYS) > total - 2048:
                self.add_error("MICE_PARSER_MEMORY", "Оставьте не менее 2048 МиБ хоста для остальных сервисов. Это минимальный резерв, не гарантия отсутствия OOM.")
        if type(total) is int:
            for key in MEMORY_KEYS:
                if values.get(key) is not None and values[key] > total:
                    self.add_error(key, "Лимит памяти превышает ОЗУ Docker-хоста.")
        cpus = self.host.get("cpus")
        if type(cpus) is int and cpus > 0:
            for key in CPU_KEYS:
                if values.get(key) is not None and values[key] > cpus:
                    self.add_error(key, "Лимит CPU превышает число CPU Docker-хоста.")
        return values


def declared():
    values = {
        "MICE_UNIFIED_ANALYSIS_ENABLED": settings.MICE_UNIFIED_ANALYSIS_ENABLED,
        "MICE_ANALYSIS_CONCURRENCY": int(os.environ.get("MICE_ANALYSIS_CONCURRENCY", "2")),
        "MICE_PARSER_CONCURRENCY": int(os.environ.get("MICE_PARSER_CONCURRENCY", "2")),
        "MICE_SANDBOX_ADDRESS_LIMIT_MIB": int(os.environ.get("MICE_SANDBOX_ADDRESS_LIMIT_MIB", "1024")),
        "MICE_PARSER_MEMORY": memory_mib(os.environ.get("MICE_PARSER_MEMORY", "3g"), 3072),
        "MICE_PARSER_CPUS": cpu_value(os.environ.get("MICE_PARSER_CPUS", "2"), 2),
        "MICE_ANALYSIS_MEMORY": memory_mib(os.environ.get("MICE_ANALYSIS_MEMORY", "1g"), 1024),
        "MICE_ANALYSIS_CPUS": cpu_value(os.environ.get("MICE_ANALYSIS_CPUS", "1"), 1),
    }
    # Old offline Compose files may not expose these settings to Web.
    # Do not guess defaults and accidentally replace custom resource limits.
    for memory, cpu in EXTRA_RESOURCES.values():
        if memory in os.environ and cpu in os.environ:
            mem = memory_mib(os.environ[memory], None)
            quota = cpu_value(os.environ[cpu], None)
            if mem is not None and quota is not None:
                values.update({memory: mem, cpu: quota})
    for key, (minimum, maximum) in TUNING_LIMITS.items():
        if key in os.environ:
            try:
                value = int(os.environ[key])
            except ValueError:
                continue
            if minimum <= value <= maximum:
                values[key] = value
    return values


def read_exchange(name):
    try:
        return performance_files.read(name) or {}
    except (OSError, ValueError):
        return {}


def env_text(values):
    return "\n".join(f"{key}={str(values[key]).lower()}{'m' if key in MEMORY_KEYS else ''}" for key in KEYS if key in values) + "\n"


@require_http_methods(["GET", "POST"])
def performance(request):
    error = admin_access(request)
    if error is not None:
        return error
    from records.workspace_options import KEY as WORKSPACE_KEY, WorkspaceOptionsForm, options
    if request.method == "POST" and request.POST.get("action") == "workspace-clear":
        from records.workspace_cache import clear_cache
        available = clear_cache()
        Audit.objects.create(actor=request.user.pk, action="workspace_cache_clear",
                             target=WORKSPACE_KEY, details={"redis_available": available})
        return redirect("performance-page")
    workspace_post = request.method == "POST" and request.POST.get("action") == "workspace"
    workspace_form = WorkspaceOptionsForm(request.POST if workspace_post else None, initial=options())
    if workspace_post and workspace_form.is_valid():
        with transaction.atomic():
            Setting.objects.update_or_create(pk=WORKSPACE_KEY, defaults={"value": workspace_form.cleaned_data})
            Audit.objects.create(actor=request.user.pk, action="workspace_performance_update",
                                 target=WORKSPACE_KEY, details=workspace_form.cleaned_data)
        return redirect("performance-page")
    effective = declared()
    saved = Setting.objects.filter(pk="performance_deployment").first()
    # Existing installations may have saved values in DB. Import only as a
    # form initial value; a deliberate Save publishes the new file.
    previous = saved.value if saved and isinstance(saved.value, dict) else {}
    stored = read_exchange("performance.json").get("values", {})
    initial = {**effective, **{k: previous[k] for k in KEYS if k in previous},
               **{k: stored[k] for k in KEYS if k in stored}}
    status = read_exchange("status.json")
    host = status.get("host", {})
    # A previous manual run is a snapshot, not an always-current host limit.
    fresh_host = host if 0 <= time.time() - host.get("at", 0) <= 180 else {}
    form = PerformanceForm(request.POST if request.method == "POST" and not workspace_post else None, initial=initial, host=fresh_host)
    if request.method == "POST" and not workspace_post and form.is_valid():
        if request.POST.get("action", "save") != "save":
            form.add_error(None, "Сохраните настройки и запустите ./apply-performance.sh на хосте.")
        else:
            try:
                with transaction.atomic():
                    Setting.objects.update_or_create(pk="performance_deployment",
                        defaults={"value": form.cleaned_data})
                    Audit.objects.create(actor=request.user.pk, action="performance_deployment_update",
                                         target="performance_deployment", details=form.cleaned_data)
                    performance_files.write("performance.json", {
                        "version": 1, "values": form.cleaned_data, "saved_at": time.time()})
            except (OSError, ValueError):
                form.add_error(None, "Не удалось записать файл настроек. Проверьте доступность хранилища Web.")
            else:
                return redirect("performance-page")
    if request.method == "GET" and request.GET.get("download") == "env":
        checked = PerformanceForm(initial, host=fresh_host)
        if checked.is_valid():
            response = HttpResponse(env_text(checked.cleaned_data), content_type="text/plain; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="mice-performance.env"'
            return response
    # Reuse existing cgroup telemetry rather than giving Web access to Docker.
    samples = latest_resource_samples().filter(service__in=RESOURCE_SERVICES)
    resource_rows = resource_history(samples, now=timezone.now(), expected=RESOURCE_SERVICES)
    actual = host.get("actual", {})
    actual_mismatch = any(
        name in actual and memory in initial and cpu in initial
        and (actual[name].get("memory_mib") != initial[memory]
             or actual[name].get("cpus") != initial[cpu])
        for name, (memory, cpu) in RESOURCE_SERVICES.items())
    pending = actual_mismatch or any(value != effective.get(key) for key, value in initial.items())
    return render(request, "records/performance.html", {
        "host": host, "status": status, "published": bool(stored),
        "resource_rows": resource_rows,
        "status_current": status.get("values") == (stored or initial),
        "parser_budget": initial["MICE_PARSER_CONCURRENCY"] * initial["MICE_SANDBOX_ADDRESS_LIMIT_MIB"] + RESERVE_MIB,
        "resource_warning": bool(host.get("memory_mib") and sum(initial.get(k, 0) for k in MEMORY_KEYS) > host["memory_mib"] * .7),
        "form": form, "service_sections": form.service_sections(actual),
        "declared_env": env_text(effective), "desired_env": env_text(initial),
        "pending": pending, "workspace_form": workspace_form,
        "workspace_redis_configured": bool(getattr(settings, "MICE_WORKSPACE_REDIS_URL", "")),
    }, status=400 if form.is_bound or workspace_form.is_bound else 200)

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
