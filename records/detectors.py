"""Native controls for the detector switches used during policy evaluation."""

from django import forms
from django.conf import settings
from django.db import connection, transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from app.text_normalizer import DEFAULTS
from policy_engine.catalog import DETECTORS
from records.ml_status import ml_status
from records.models import Audit, MLDataset, Setting
from records.operations import admin_access
from records.workspace import access


class DetectorForm(forms.Form):
    enabled = forms.BooleanField(required=False, label="Включить детектор")


class SemanticForm(DetectorForm):
    threshold = forms.FloatField(min_value=0.01, max_value=1.0, label="Порог косинусного сходства")


class HorizonForm(DetectorForm):
    device = forms.ChoiceField(choices=[("cpu", "CPU"), ("cuda", "GPU (CUDA, требуется подготовленный worker)")], initial="cpu", label="Устройство Horizon")
    backend = forms.ChoiceField(choices=[("pytorch", "PyTorch"), ("onnx-fp32", "ONNX Runtime FP32")],
                                required=False, initial="pytorch", label="Движок инференса")
    dataset = forms.ModelChoiceField(queryset=MLDataset.objects.none(), required=False,
                                     label="Контрольная выборка")

    def __init__(self, *args, can_validate=False, **kwargs):
        super().__init__(*args, **kwargs)
        if can_validate:
            self.fields["dataset"].queryset = MLDataset.objects.order_by("name", "pk").only("name")
            self.fields["dataset"].label_from_instance = lambda row: row.name
        else:
            self.fields.pop("dataset")


class NormalizerForm(DetectorForm):
    mode = forms.ChoiceField(required=False, widget=forms.HiddenInput, choices=[
        ("detect", "Отмечать искажения"), ("augment", "Дополнять разрешённые запросы LLM"),
    ])
    apply_keywords = forms.BooleanField(required=False, label="Ключевые слова и совместимые Regex")
    apply_neural = forms.BooleanField(required=False, label="Передавать нормализованный текст ML и Horizon")
    apply_llm = forms.BooleanField(required=False, label="Добавлять восстановленный вариант в разрешённые запросы LLM")
    rut5_enabled = forms.BooleanField(required=False, label="Использовать RuT5 Small Normalizer (экспериментально)")
    rut5_scope = forms.ChoiceField(required=False, label="Область применения RuT5", choices=[
        ("selective", "Только фрагменты с обнаруженными искажениями"), ("all", "Весь русский текст"),
    ])
    sensitivity = forms.ChoiceField(label="Чувствительность", choices=[
        ("low", "Низкая — Unicode и невидимые символы"), ("medium", "Средняя — подмена букв и цифр"),
        ("high", "Высокая — дополнительно разделённые буквы"),
    ])

    def clean(self):
        values = super().clean()
        if self.data.get("normalizer_v2") == "1":
            values["mode"] = "augment" if values.pop("apply_llm", False) else "detect"
        else:
            # Backward-compatible old form posts, not silent activation.
            values.pop("apply_llm", None)
            values["apply_keywords"] = True
        values["mode"] = values.get("mode") or "detect"
        values["rut5_scope"] = values.get("rut5_scope") or "selective"
        return values


@transaction.atomic
def update_detector(actor, name, values):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('native-configuration'))")
    if name == "normalizer":
        key, action = name, "normalizer_config"
        stored = values
    else:
        key, action = "detectors", "detector_config"
        row = Setting.objects.filter(pk=key).first()
        stored = {**(row.value if row else {}), name: values["enabled"]}
    Setting.objects.update_or_create(pk=key, defaults={"value": stored})
    if name == "semantic" and "threshold" in values:
        Setting.objects.update_or_create(pk="semantic_detection", defaults={"value": {"threshold": values["threshold"]}})
    if name == "horizon" and "device" in values:
        from records.onnx_horizon import validate_selection
        row = Setting.objects.select_for_update().filter(pk="horizon_detection").first()
        current = row.value if row else {}
        backend = values.get("backend") or current.get("backend", "pytorch")
        validate_selection(values["device"], backend, current)
        stored = {**current, "device": values["device"]}
        if values.get("backend") or "backend" in current:
            stored["backend"] = backend
        Setting.objects.update_or_create(pk="horizon_detection", defaults={"value": stored})
    Audit.objects.create(actor=actor.pk, action=action, target=name, details=values)


@require_http_methods(["GET", "POST"])
def detectors(request):
    denied = access(request)
    if denied is not None:
        return denied
    admin = request.user.has_perm("identity.administer")
    if request.method == "GET" and request.GET.get("preview_job"):
        if not admin:
            return JsonResponse({"error": "Недостаточно прав"}, status=403)
        from records.normalizer_preview import status
        result = status(request.user, request.GET["preview_job"])
        response = JsonResponse(result or {"error": "Проверка не найдена или истекла"}, status=200 if result else 404)
        response["Cache-Control"] = "no-store"
        return response
    selected = request.POST.get("detector") if request.method == "POST" else request.GET.get("edit")
    if selected == "llm" and request.method == "GET":
        return redirect("llm-page")
    if selected and selected not in DETECTORS:
        return HttpResponseBadRequest("Неизвестный детектор")
    stored = dict(Setting.objects.filter(pk__in=["detectors", "normalizer", "semantic_detection"]).values_list("pk", "value"))
    flags = stored.get("detectors", {})
    normalizer = {**DEFAULTS, **stored.get("normalizer", {})}
    normalizer_initial = {**normalizer, "apply_llm": normalizer["mode"] == "augment"}
    from records.semantic_status import semantic_status
    semantic = semantic_status(flags, stored.get("semantic_detection"))
    from records.horizon_status import horizon_status
    horizon = horizon_status(flags)
    rows = {}
    for key, (title, engine, categories) in DETECTORS.items():
        if key == "llm":
            from pipeline.llm_control import configuration, readiness
            state = readiness(configuration())
            rows[key] = {"id": key, "name": title, "engine": engine, "categories": categories,
                         "enabled": state["configured"] and state["gate"], "available": state["gate"],
                         "status_label": state["label"]}
            continue
        if key == "ml":
            rows[key] = {"id": key, "name": title, "engine": engine, "categories": categories, **ml_status()}
            continue
        available = key != "antivirus" or bool(settings.MICE_CLAMAV_HOST)
        rows[key] = {"id": key, "name": title, "engine": engine, "categories": categories, "available": available,
                     "enabled": normalizer["enabled"] if key == "normalizer" else available and flags.get(key, True)}
    rows["semantic"]["readiness"] = semantic
    rows["semantic"]["enabled"] = semantic["configured"]
    rows['horizon'].update(readiness=horizon, enabled=horizon['configured'])
    form = None
    if selected:
        form_class = NormalizerForm if selected == "normalizer" and request.POST.get("action") != "toggle" else DetectorForm
        initial = normalizer_initial if selected == "normalizer" else {"enabled": flags.get(selected, selected != 'horizon') and selected != "ml"}
        if selected == "semantic" and request.POST.get("action") != "toggle":
            form_class = SemanticForm
            initial["threshold"] = semantic["threshold"]
        if selected == "horizon" and request.POST.get("action") != "toggle":
            form_class = HorizonForm
            row = Setting.objects.filter(pk="horizon_detection").first()
            initial["device"] = (row.value if row else {}).get("device", "cpu")
            initial["backend"] = (row.value if row else {}).get("backend", "pytorch")
        kwargs = {"can_validate": admin and request.user.has_perm("identity.view_originals")} if form_class is HorizonForm else {}
        form = form_class(request.POST if request.method == "POST" else None, initial=initial, **kwargs)
    if request.method == "POST":
        denied = admin_access(request)
        if denied is not None:
            return denied
        if not selected or selected in {"ml", "llm"}:
            return HttpResponseBadRequest("Изменение недоступно")
        if selected == "normalizer" and request.POST.get("action") == "normalizer_preview":
            if not form.is_valid():
                return JsonResponse({"error": "Некорректные параметры", "fields": form.errors.get_json_data()}, status=400)
            from records.normalizer_preview import queue, MAX_PREVIEW_CHARS
            text = request.POST.get("preview_text", "")
            if not text.strip() or len(text) > MAX_PREVIEW_CHARS:
                return JsonResponse({"error": f"Введите текст (до {MAX_PREVIEW_CHARS} символов)."}, status=400)
            if not form.cleaned_data["enabled"] or not form.cleaned_data["rut5_enabled"]:
                from app.normalizer_pipeline import preview
                response = JsonResponse({"status": "DONE", "result": preview(text, form.cleaned_data)})
                response["Cache-Control"] = "no-store"
                return response
            try:
                job = queue(request.user, text, form.cleaned_data)
            except ValueError as exc:
                return JsonResponse({"error": str(exc)}, status=400)
            response = JsonResponse({"id": str(job.pk), "status": job.status}, status=202)
            response["Cache-Control"] = "no-store"
            return response
        if form.is_valid():
            values = form.cleaned_data
            if selected == "normalizer" and request.POST.get("action") == "toggle":
                values = {**normalizer, "enabled": values["enabled"]}
            try:
                if selected == "horizon" and request.POST.get("action") == "validate_onnx":
                    if not request.user.has_perm("identity.view_originals"):
                        return HttpResponseBadRequest("Требуется доступ к контрольным примерам")
                    from records.onnx_horizon import queue_validation
                    dataset = values.get("dataset")
                    queue_validation(request.user, dataset.pk if dataset else None)
                    return redirect(request.path + "?edit=horizon")
                values.pop("dataset", None)
                if values.get("backend") == "":
                    values.pop("backend")
                update_detector(request.user, selected, values)
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                if selected == "normalizer" and request.POST.get("action") != "toggle":
                    return redirect(request.path + "?edit=normalizer&saved=1")
                return redirect("detectors-page")
    return render(request, "records/detectors.html", {
        "rows": rows.values(), "selected": rows.get(selected), "form": form, "admin": admin,
        "normalizer_saved": request.GET.get("saved") == "1", "normalizer_invalid": request.method == "POST",
    }, status=400 if request.method == "POST" else 200)
