"""Live OCR configuration and administrator-only, expiring manual sessions."""

import base64
import json
import logging
from concurrent.futures import ThreadPoolExecutor

import httpx
from django import forms
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from app.ocr_limits import cpu_seconds, request_seconds
from pipeline.config import limits
from pipeline.parser_client import call
from records.models import Audit, Setting
from records.operations import admin_access

PROVIDERS = (("rapidocr", "RapidOCR"), ("tesseract", "Tesseract (русский + английский)"), ("surya", "Surya 0.24.0"))
MODES = (("fast", "Быстрый"), ("adaptive", "Адаптивный"), ("full", "Полный"))
LIMITS = {
    "sample_limit": (15, 2, 15, "Максимум страниц на документ в адаптивном режиме"),
    "cpu_budget": (1200, 1, 1200, "Бюджет CPU на страницу, с"),
    "page_seconds": (30, 5, 120, "Лимит времени страницы, с"),
    "foreground_seconds": (90, 10, 180, "Бюджет OCR до фоновой очереди, с"),
    "attachment_seconds": (900, 20, 3600, "Бюджет OCR на вложение, с"),
    "page_attempts": (3, 1, 5, "Попыток на страницу"),
    "service_attempts": (3, 1, 5, "Попыток при недоступности сервиса"),
    "max_pixels": (4_000_000, 1_000_000, 25_000_000, "Бюджет растра на страницу, пикселей"),
}
TTL = 900
MAX_BYTES = 10 * 1024**2


def defaults():
    return {"enabled": settings.MICE_OCR_ENABLED, "provider": "rapidocr", "mode": "adaptive",
            **{name: spec[0] for name, spec in LIMITS.items()}}


def configuration():
    row = Setting.objects.filter(pk="ocr").first()
    values = defaults() | (row.value if row else {})
    if values["provider"] == "paddleocr":
        values["provider"] = "rapidocr"
        Setting.objects.filter(pk="ocr", value=row.value).update(value=values)
    if values["provider"] not in dict(PROVIDERS) or not isinstance(values["enabled"], bool):
        raise ValueError("Invalid OCR configuration")
    if values["mode"] not in dict(MODES) or any(
        type(values[key]) is not int or not low <= values[key] <= high
        for key, (_, low, high, _) in LIMITS.items()
    ):
        raise ValueError("Invalid OCR limits")
    return values


class OCRForm(forms.Form):
    enabled = forms.BooleanField(required=False, label="OCR включён")
    provider = forms.ChoiceField(choices=PROVIDERS, label="Активный провайдер")
    mode = forms.ChoiceField(choices=MODES, required=False, label="Режим обработки")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key, (default, low, high, label) in LIMITS.items():
            self.fields[key] = forms.IntegerField(required=False, initial=default, min_value=low, max_value=high,
                                                  label=label)
        caps = ", ".join(f"{label} — {cpu_seconds(provider)}" for provider, label in PROVIDERS)
        self.fields["cpu_budget"].help_text = f"Верхний предел сервиса, с: {caps}."
        self.fields["foreground_seconds"].help_text = "Остаток выбранных страниц переносится в фоновую очередь."

    def clean(self):
        values = super().clean()
        initial = defaults() | self.initial
        for key in ("mode", *LIMITS):
            if key in values and values[key] in ("", None):
                values[key] = initial[key]
        if "provider" in values and "page_seconds" in values:
            window = request_seconds(values["provider"], max(values["page_seconds"], 60))
            if window + 12 >= limits("ocr_deep")["soft"]:
                self.add_error("page_seconds", "Лимит страницы превышает доступное время фонового обработчика.")
            if values.get("attachment_seconds", 0) < window:
                self.add_error("attachment_seconds", "Бюджет вложения должен покрывать время запроса страницы.")
        return values


class TestForm(forms.Form):
    provider = forms.ChoiceField(choices=PROVIDERS, label="Провайдер для теста")
    document = forms.FileField(required=False, label="Документ (до 10 МиБ)")
    token = forms.CharField(required=False, widget=forms.HiddenInput)
    force_ocr = forms.BooleanField(required=False, initial=True, label="Принудительный OCR PDF")


def availability(provider):
    url = settings.MICE_SURYA_URL if provider == "surya" else settings.MICE_OCR_PARSER_URL
    try:
        response = httpx.get(url.rstrip("/") + "/health?provider=" + provider, timeout=4, trust_env=False)
        response.raise_for_status()
        return {"provider": provider, "available": True, **response.json()}
    except (httpx.HTTPError, ValueError):
        return {"provider": provider, "available": False}


def purge():
    from records.models import OCRTestDocument
    OCRTestDocument.objects.filter(expires_at__lte=timezone.now()).delete()


def document_for(request, token):
    from records.models import OCRTestDocument
    identifier = signing.loads(token, salt="ocr-test", max_age=TTL)
    return OCRTestDocument.objects.get(pk=identifier, owner=str(request.user.pk), expires_at__gt=timezone.now())


@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    from pipeline.ocr_monitoring import monitor_context

    if request.method == "GET" and request.headers.get("HX-Target") == "ocr-monitor":
        response = render(request, "records/_ocr_monitor.html", monitor_context(request.GET))
        response["Cache-Control"] = "no-store"
        return response
    purge()
    action = request.POST.get("action", "")
    values = configuration()
    form = OCRForm(request.POST if action == "save" else None, initial=values)
    test = TestForm(request.POST if action == "test" else None, request.FILES or None,
                    auto_id="test_%s", initial={"provider": values["provider"], "token": request.GET.get("token", "")})
    context = {"form": form, "test_form": test, **monitor_context(request.GET)}
    if action == "test" and not test.is_valid():
        context["error"] = "Проверьте параметры теста."
    if action == "save" and form.is_valid():
        with transaction.atomic():
            Setting.objects.update_or_create(pk="ocr", defaults={"value": form.cleaned_data})
            Audit.objects.create(actor=request.user.pk, action="ocr_configuration", target="ocr", details=form.cleaned_data)
        context["notice"] = "Настройки сохранены. Выполняющиеся задания сохраняют свои настройки."
    if action == "test" and test.is_valid():
        try:
            from datetime import timedelta
            from records.models import OCRTestDocument
            upload = test.cleaned_data["document"]
            token = test.cleaned_data["token"]
            if upload:
                if OCRTestDocument.objects.filter(owner=str(request.user.pk)).count() >= 3:
                    raise ValueError("Temporary document limit")
                if upload.size > MAX_BYTES:
                    raise ValueError("size")
                data = upload.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("size")
                logging.getLogger(__name__).info("OCR test stage=preview provider=%s", test.cleaned_data["provider"])
                # Isolated rasterization validates the format before storage.
                call("preview", data, json.dumps({"page": 1}))
                suffix = ".pdf" if data.startswith(b"%PDF-") else ".png"
                document = OCRTestDocument.objects.create(owner=str(request.user.pk), data=data, name="document" + suffix,
                                                         expires_at=timezone.now() + timedelta(seconds=TTL))
                token = signing.dumps(str(document.pk), salt="ocr-test")
            else:
                document = document_for(request, token)
            context["token"] = token
            logging.getLogger(__name__).info("OCR test stage=inference provider=%s", test.cleaned_data["provider"])
            result = call("extract", bytes(document.data), document.name, ocr=True,
                          provider=test.cleaned_data["provider"], force_ocr=test.cleaned_data["force_ocr"])
            pages = result.get("details", {}).get("ocr", [])
            scores = [b["confidence"] for p in pages for b in p.get("blocks", []) if b.get("confidence") is not None]
            context.update(result=result, seconds=sum(p.get("seconds", 0) for p in pages),
                           pages=result.get("details", {}).get("pages", 0),
                           confidence=round(sum(scores) / len(scores), 3) if scores else None)
            if result.get("status") == "FAILED":
                context["error"] = "Распознавание завершилось ошибкой. Другой провайдер не использовался."
            test.data = test.data.copy()
            test.data["token"] = token
        except Exception as exc:
            # Never log document bytes, tokens, names or exception messages.
            logging.getLogger(__name__).warning("OCR test failed provider=%s error_type=%s",
                                               test.cleaned_data["provider"], type(exc).__name__)
            context["error"] = "Не удалось обработать документ: проверьте формат, размер и доступность выбранного OCR. Автозамена отключена."
    with ThreadPoolExecutor(max_workers=3) as pool:
        context["providers"] = list(pool.map(availability, dict(PROVIDERS)))
    response = render(request, "records/ocr.html", context)
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["GET"])
def preview(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    try:
        document = document_for(request, request.GET.get("token", ""))
        result = call("preview", bytes(document.data), json.dumps({"page": int(request.GET.get("page", 1))}))
        response = HttpResponse(base64.b64decode(result["image"]), content_type="image/png")
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception:
        return HttpResponse(status=404)