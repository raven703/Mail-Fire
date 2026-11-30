"""Administrator-only LLM settings. All network probes run in the LLM worker."""
from django import forms
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from app.llm_analyzer import valid_base_url
from pipeline.llm_control import configuration as options_for, readiness, schedule_probe
from records.models import Audit, Category, Setting
from records.operations import admin_access


class LLMForm(forms.Form):
    enabled = forms.BooleanField(required=False, label="Включить внешний LLM-анализ")
    base_url = forms.CharField(max_length=2048, required=False, label="Адрес API (Base URL)",
        help_text="HTTPS, например https://llm.example.local/v1. /chat/completions добавляется автоматически.")
    model = forms.CharField(max_length=160, required=False, label="Название модели")
    routing = forms.ChoiceField(label="Режим анализа", choices=[
        ("selected", "Все письма по выбранным категориям"),
        ("uncertain", "Неуверенные результаты других детекторов"),
        ("both", "Оба режима"),
    ])
    categories = forms.ModelMultipleChoiceField(queryset=Category.objects.none(), required=False,
        label="Категории для LLM", help_text="Используются в режиме выбранных категорий и в объединённом режиме.")
    min_confidence = forms.FloatField(min_value=0, max_value=1, initial=0.75, label="Минимальная уверенность")
    timeout_seconds = forms.IntegerField(min_value=2, max_value=120, initial=30, label="Таймаут запроса, с")
    max_chars = forms.IntegerField(min_value=200, max_value=20000, initial=8000, label="Лимит текста, символов")
    allow_external_content = forms.BooleanField(required=False, label="Разрешить передачу текста письма на указанный endpoint")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["categories"].queryset = Category.objects.filter(active=True).order_by("name")

    def clean_base_url(self):
        value = self.cleaned_data["base_url"].strip().rstrip("/")
        if value and not valid_base_url(value):
            raise forms.ValidationError("Укажите HTTPS Base URL без credentials/query/fragment.")
        if value.endswith("/chat/completions"):
            raise forms.ValidationError("Укажите базовый адрес API без /chat/completions.")
        return value

    def clean(self):
        data = super().clean()
        if data.get("enabled"):
            if not data.get("base_url") or not data.get("model"):
                raise forms.ValidationError("Для включения укажите адрес API и модель.")
            if not data.get("allow_external_content"):
                raise forms.ValidationError("Для анализа подтвердите передачу текста на указанный endpoint.")
            if data.get("routing") == "selected" and not data.get("categories"):
                raise forms.ValidationError("Выберите хотя бы одну категорию.")
        return data


@require_http_methods(["GET", "POST"])
def configuration(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    values = options_for()
    action = request.POST.get("action", "save")
    form = LLMForm(request.POST if request.method == "POST" and action == "save" else None, initial=values)
    notice = ""
    if request.method == "POST" and action == "probe":
        try:
            job = schedule_probe(values, request.user.pk)
            Audit.objects.create(actor=request.user.pk, action="llm_connectivity_probe",
                                 target=str(job.pk), details={})
            return redirect("llm-page")
        except (ValueError, Setting.DoesNotExist):
            notice = "Сначала сохраните адрес и модель; убедитесь, что LLM разрешён развёртыванием."
    if request.method == "POST" and action == "save" and form.is_valid():
        data = {**form.cleaned_data, "categories": [cat.pk for cat in form.cleaned_data["categories"]]}
        with transaction.atomic():
            Setting.objects.update_or_create(pk="llm_analyzer", defaults={"value": data})
            Audit.objects.create(actor=request.user.pk, action="llm_configuration", target="llm_analyzer",
                details={"enabled": data["enabled"], "routing": data["routing"], "categories": data["categories"]})
        return redirect("llm-page")
    response = render(request, "records/llm.html", {"form": form, "state": readiness(values), "notice": notice},
                      status=400 if form.is_bound else 200)
    response["Cache-Control"] = "no-store"
    return response
