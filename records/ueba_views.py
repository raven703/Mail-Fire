"""Permission-checked UEBA views; no fitting or collection in web requests."""
from datetime import timedelta

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.http import HttpResponseBadRequest
from django.http import QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from records.communications import canonical, contacts
from records.models import Address, Audit, Setting, UebaDaily, UebaDay, UebaProfile, UebaSignal
from records.operations import admin_access
from records.ueba import inside, local_day, scoped_entity, training_ok
from records.ueba_config import KEY, UebaSettingsForm, active, configuration, defaults, save, with_registry
from records.ueba_engine import FEATURES
from records.ui_filters import pagination_query
from records.workspace import access

STATUS_LABELS = {"collecting": "Накопление данных", "preliminary": "Предварительный", "ready": "Сформирован",
                 "archived": "Архивный", "stale": "Устарел"}
SIGNAL_LABELS = {"new": "Не рассмотрен", "allowed": "Допустимая активность", "confirmed": "Подтверждённое отклонение"}
KIND_LABELS = {"employee": "Сотрудник", "address": "Внутренний адрес", "group": "Рассылка",
               "service": "Служебный ящик", "shared": "Общий ящик"}
DETECTOR_LABELS = {**{key: spec[0] for key, spec in FEATURES.items()}, "isolation_forest": "Isolation Forest"}


def profile_label(profile, today):
    if profile.identity_id and not profile.identity.active:
        return STATUS_LABELS["archived"]
    if profile.last_activity and (today - profile.last_activity.date()).days > 30:
        return STATUS_LABELS["stale"]
    return STATUS_LABELS.get(profile.status, profile.status)


def signal_label(row):
    row.detector_label = DETECTOR_LABELS.get(row.detector, row.detector)
    row.status_label = SIGNAL_LABELS.get(row.status, row.status)
    return row


def profile_context(profile, today):
    profile.state_label = profile_label(profile, today)
    profile.kind_label = KIND_LABELS.get(profile.kind, profile.kind)
    profile.progress = min(100, round(profile.baseline.get("eligible_days", 0) * 100 / 30),
                           round(profile.baseline.get("eligible_messages", 0) * 100 / 100))
    profile.baseline_source = {"individual": "Индивидуальный", "department": "Подразделение"}.get(
        profile.baseline.get("reference"), "Недостаточно данных")
    return profile


@never_cache
@require_GET
def dashboard(request):
    denied = access(request, originals=True)
    if denied is not None:
        return denied
    config = configuration()
    today = local_day(timezone.now(), config)
    tab = request.GET.get("tab", "signals")
    if tab not in {"signals", "profiles", "detectors", "state"}:
        return HttpResponseBadRequest("Неизвестная вкладка")
    generations = sorted(set(UebaDay.objects.values_list("generation", flat=True).distinct()) | {config["generation"]}, reverse=True)
    try:
        generation = int(request.GET.get("generation", config["generation"]))
    except (ValueError, TypeError):
        generation = config["generation"]
    if generation not in generations:
        generation = config["generation"]
    current = generation == config["generation"]
    profiles = UebaProfile.objects.filter(generation=generation)
    signals = UebaSignal.objects.filter(daily__day__generation=generation)
    context = {"config": config, "enabled": active(config), "tab": tab, "generation": generation,
               "generations": generations, "current_generation": current,
               "can_review": request.user.has_perm("identity.investigate"),
               "can_config": request.user.has_perm("identity.administer"),
               "pagination_query": pagination_query(request.GET)}
    if tab == "signals":
        query = request.GET.get("q", "").strip()[:200]
        status = request.GET.get("status", "new")
        rows = signals.select_related("daily__profile", "daily__day")
        if status in SIGNAL_LABELS:
            rows = rows.filter(status=status)
        if query:
            rows = rows.filter(Q(daily__profile__label__unicode_icontains=query) | Q(daily__profile__department__unicode_icontains=query))
        detector = request.GET.get("detector", "")
        if detector in DETECTOR_LABELS:
            rows = rows.filter(detector=detector)
        page = Paginator(rows.order_by("-daily__day__date", "-score", "-pk"), 50).get_page(request.GET.get("page"))
        for row in page:
            signal_label(row)
        context.update(page=page, query=query, selected_status=status, signal_statuses=SIGNAL_LABELS,
                       detector_labels=DETECTOR_LABELS, selected_detector=detector)
    elif tab == "profiles":
        query = request.GET.get("q", "").strip()[:200]
        rows = profiles.select_related("identity")
        if query:
            rows = rows.filter(Q(label__unicode_icontains=query) | Q(department__unicode_icontains=query))
        department = request.GET.get("department", "")[:200]
        kind = request.GET.get("kind", "")
        if department:
            rows = rows.filter(department=department)
        if kind in KIND_LABELS:
            rows = rows.filter(kind=kind)
        page = Paginator(rows.order_by("label", "pk"), 50).get_page(request.GET.get("page"))
        for row in page:
            profile_context(row, today)
        groups = profiles.filter(kind="employee").exclude(department="").values("department").annotate(
            total=Count("pk"), ready=Count("pk", filter=Q(status="ready"))).order_by("department")[:100]
        context.update(page=page, query=query, department=department, groups=groups,
                       kinds=KIND_LABELS, selected_kind=kind)
    elif tab == "detectors":
        context["detectors"] = [{"key": key, "label": spec[0], "unit": spec[1], **config["detectors"][key]}
                                for key, spec in FEATURES.items()]
    else:
        days = UebaDay.objects.filter(generation=generation)
        counts = profiles.aggregate(total=Count("pk"), ready=Count("pk", filter=Q(status="ready")),
                                    preliminary=Count("pk", filter=Q(status="preliminary")),
                                    collecting=Count("pk", filter=Q(status="collecting")),
                                    forest_ready=Count("pk", filter=Q(baseline__forest__status="ready")))
        recent = days.order_by("-date")[:30]
        statuses = dict(days.values("stage").annotate(n=Count("pk")).values_list("stage", "n"))
        progress = days.exclude(stage="complete").order_by("date").first()
        if current and config["include_employees"] and config["domains"]:
            perimeter = Q()
            for domain in config["domains"]:
                perimeter |= Q(email__iendswith="@" + domain)
            employee_ids = (Address.objects.filter(perimeter, identity__active=True)
                            .exclude(kind__in=["external", "shared", "service", "group"])
                            .values("identity_id").distinct())
            counts["in_scope"] = employee_ids.count()
            counts["unobserved"] = employee_ids.exclude(identity_id__in=profiles.filter(
                kind="employee").values("identity_id")).count()
        context.update(counts=counts, recent_days=recent, day_stats=statuses, progress=progress,
            unresolved=days.filter(unparsed__gt=0).count(), current_open=signals.filter(status="new", current=True).count())
        from records.models import Message
        first = Message.objects.filter(created_at__gte=timezone.now() - timedelta(days=config["history_days"])
            ).order_by("created_at").values_list("created_at", flat=True).first()
        expected = (today - local_day(first, config)).days + 1 if first else 1
        complete = days.filter(stage="complete", unparsed=0, date__lte=today,
            date__gte=today - timedelta(days=config["history_days"])).count()
        context.update(expected_days=expected, complete_days=complete,
                       archive_progress=min(100, round(100 * complete / max(1, expected))))
    return render(request, "records/ueba.html", context)


@never_cache
@require_http_methods(["GET", "POST"])
def settings_page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    config = configuration()
    if request.method == "POST" and request.POST.get("action") == "rebuild":
        # Explicit rebuild preserves previous generation and findings. It is
        # not secretly triggered by opening a dashboard.
        with transaction.atomic():
            row, _ = Setting.objects.get_or_create(pk=KEY, defaults={"value": defaults()})
            row = Setting.objects.select_for_update().get(pk=KEY)
            value = {**defaults(), **row.value}
            if not active(with_registry(value)):
                return HttpResponseBadRequest("Сначала включите UEBA и задайте область")
            value["generation"] += 1
            row.value = value
            row.save(update_fields=["value"])
            Audit.objects.create(actor=request.user.pk, action="ueba_rebuild", target=KEY,
                                 details={"generation": value["generation"]})
        return redirect("ueba-settings")
    form = UebaSettingsForm(request.POST if request.method == "POST" else None, config=config)
    if request.method == "POST" and form.is_valid():
        save(form, request.user.pk)
        return redirect("ueba-settings")
    detector_forms = [{"label": spec[0], "unit": spec[1], "fields": [form[key + "_" + field] for field in
                      ("enabled", "mode", "sensitivity", "threshold")]} for key, spec in FEATURES.items()]
    general = ("history_days", "retention_days", "timezone", "work_start", "work_end", "forest_sensitivity")
    scope = ("include_employees", "include_unlinked", "include_service", "exclude_spam")
    return render(request, "records/ueba_settings.html", {
                  "form": form, "base_fields": [form[name] for name in general],
                  "scope_fields": [form[name] for name in scope],
                  "detector_forms": detector_forms, "config": config, "enabled": active(config)},
                  status=400 if request.method == "POST" else 200)


@never_cache
@require_GET
def profile_page(request, profile_id):
    denied = access(request, originals=True)
    if denied is not None:
        return denied
    config = configuration()
    profile = profile_context(get_object_or_404(UebaProfile.objects.select_related("identity"), pk=profile_id),
                              local_day(timezone.now(), config))
    rows = list(profile.days.select_related("day").order_by("-day__date")[:90])
    top = max((row.values.get("outgoing", 0) for row in rows), default=0) or 1
    for row in rows:
        row.width = min(100, round(row.values.get("outgoing", 0) * 100 / top))
    signals = [signal_label(row) for row in UebaSignal.objects.filter(daily__profile=profile).select_related(
        "daily__day").order_by("-daily__day__date", "-score", "-pk")[:50]]
    # Historical messages are linked through stored observation IDs, not today's
    # aliases, which may have changed owner. The list applies the same ACL.
    params = QueryDict(mutable=True)
    now = timezone.now()
    params.update({"ueba_profile": str(profile.pk), "range": "custom", "start": (
        now - timedelta(days=config["history_days"])).isoformat(), "end": now.isoformat()})
    messages_url = reverse("messages-page") + "?" + params.urlencode()
    return render(request, "records/ueba_profile.html", {"profile": profile, "rows": rows, "signals": signals,
                  "messages_url": messages_url, "can_review": request.user.has_perm("identity.investigate"),
                  "current_generation": profile.generation == config["generation"]})


@never_cache
@require_POST
def feedback(request, signal_id):
    denied = access(request, originals=True) or access(request, write=True)
    if denied is not None:
        return denied
    status = request.POST.get("status")
    if status not in SIGNAL_LABELS:
        return HttpResponseBadRequest("Неизвестное решение")
    with transaction.atomic():
        # Lock order matches the worker (configuration, daily, signal).
        config_row, _ = Setting.objects.get_or_create(pk=KEY, defaults={"value": defaults()})
        Setting.objects.select_for_update().get(pk=config_row.pk)
        entry = get_object_or_404(UebaSignal, pk=signal_id)
        daily = UebaDaily.objects.select_for_update().select_related("day").get(pk=entry.daily_id)
        signal = UebaSignal.objects.select_for_update().get(pk=signal_id)
        signal.status, signal.reviewed_by, signal.reviewed_at = status, request.user.pk, timezone.now()
        signal.save(update_fields=["status", "reviewed_by", "reviewed_at"])
        daily.training_allowed = training_ok(daily)
        daily.save(update_fields=["training_allowed"])
        Audit.objects.create(actor=request.user.pk, action="ueba_feedback", target=str(signal.pk), details={"status": status})
    return redirect("ueba-profile", profile_id=daily.profile_id)


def profile_message_ids(request):
    from records.models import UebaObservation
    rows = UebaObservation.objects.none()
    if not request.user.has_perm("identity.view_originals"):
        return rows.values("message_id")
    try:
        profile_id = int(request.GET["ueba_profile"])
    except (ValueError, TypeError):
        return rows.values("message_id")
    profile = get_object_or_404(UebaProfile, pk=profile_id)
    return UebaObservation.objects.filter(day__generation=profile.generation,
        profile_keys__contains=[profile.key]).values("message_id")


def catalog_profile(identity=None, email=""):
    """Read-only integration, caller must already have view_originals."""
    config = configuration()
    if identity:
        key = "employee:" + str(identity.pk)
    else:
        email = canonical(email)
        if not email:
            return None
        candidates = list(Address.objects.annotate(canonical_email=Lower("email")).filter(
            canonical_email=email).select_related("identity"))
        entity = scoped_entity(email, candidates, config)
        key = entity["key"] if entity else "address:" + email
    row = UebaProfile.objects.filter(generation=config["generation"], key=key).select_related("identity").first()
    if row:
        return profile_context(row, local_day(timezone.now(), config))
    return None


def message_context(message):
    """Day-level contextual signals, never imply that the individual mail triggered DLP."""
    config = configuration()
    sender = canonical(message.sender)
    if not inside(sender, config["domains"]):
        return []
    from records.models import UebaObservation
    snapshot = UebaObservation.objects.filter(day__generation=config["generation"],
        message_id=message.pk).values_list("entities", flat=True).first()
    entity = snapshot.get(sender) if snapshot else None
    if not entity:
        return []
    rows = UebaSignal.objects.filter(daily__day__generation=config["generation"],
             daily__day__date=local_day(message.created_at, config), daily__profile__key=entity["key"],
             current=True).select_related("daily__profile").order_by("-score")[:7]
    return [signal_label(row) for row in rows]
