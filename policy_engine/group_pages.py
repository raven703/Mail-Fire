"""Category group editor and a dry-run route on the existing worker queues."""
import base64
import json
from uuid import uuid4
from time import monotonic
from django.utils import timezone

from django.conf import settings
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from app.rule_groups import OFFICE_CATEGORY, PRIORITY_KEYS, document_group, threat_groups, validate_groups, validate_threat_groups
from pipeline.evidence import configuration
from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.models import Audit, Category, CategoryRule, Message, Policy


def draft_config(category, groups):
    if document_group(groups):
        raise ValueError("Для группы с анализом целого документа проверьте контрольное письмо через полный переанализ.")
    config = configuration()
    bucket = next((b for b in config["groups"] if b["category"]["id"] == category.pk), None)
    if bucket is None:
        raise ValueError("Для прогона включите категорию и хотя бы одно правило.")
    bucket["category"]["combination"] = {"groups": groups}
    return {**config, "groups": [bucket]}


def trial_settings(request):
    return {"owner": str(request.user.pk), "submitted_at": timezone.now().isoformat(), "allow_llm": request.POST.get("allow_llm") == "on",
            "internal_domains": settings.MICE_INTERNAL_DOMAINS,
            "policies": list(Policy.objects.order_by("priority", "id").values(
                "id", "name", "enabled", "archived", "shadow", "conditions"))}


def prepare_trial(job):
    from pipeline.analysis import validate
    from pipeline.grouped_detection import worker_kind
    from pipeline.parser_client import call
    from records.ocr_settings import configuration as ocr_configuration

    config = job.payload["configuration"]
    ocr = ocr_configuration()
    tick = monotonic()
    result = call("analyze_message", json.dumps({
        "original": job.payload["upload"], "configuration": {**config, "groups": []},
        "ocr_enabled": ocr["enabled"], "ocr_provider": ocr["provider"],
    }).encode())
    parsed, rows, evidence = validate(result)
    config = {**config, "attachment_ocr": {row["id"]: row["details"] for row in rows}}
    trial = {**job.payload["trial"], "sender": parsed["sender"], "recipients": parsed["recipients"],
             "subject": parsed["subject"], "parse_ms": round((monotonic() - tick) * 1000, 2),
             "extraction": [{"document": row["name"], "status": row["status"], "chars": len(row["text"])} for row in rows]}
    parts = [["subject", "", parsed["subject"]], ["body", "", parsed["text"]]]
    parts.extend([row["id"], row["name"], row["text"]] for row in rows)
    trial["sources"] = [{"document": "Тема" if key == "subject" else "Тело письма" if key == "body" else name,
                         "chars": len(content)} for key, name, content in parts]
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        following = enqueue(worker_kind(config), {"configuration": config, "trial": trial,
                            "parts": parts, "references": evidence["findings"]}, "trial:" + str(job.pk), max_attempts=1)
        current.payload = {key: value for key, value in current.payload.items() if key != "upload"}
        current.save(update_fields=["payload"])
        finish(job.pk, job.token, {"next_job": str(following.pk)})


def start_trial(request, category, groups):
    trial, config = trial_settings(request), draft_config(category, groups)
    trial["category_id"] = category.pk
    upload = request.FILES.get("mail")
    identifier = request.POST.get("message_id", "").strip() or request.POST.get("message", "").strip()
    if bool(upload) == bool(identifier):
        raise ValueError("Выберите письмо или загрузите один файл.")
    key = "category-trial:" + uuid4().hex
    if upload:
        if not upload.name.lower().endswith(".eml") or not 0 < upload.size <= settings.MICE_MAX_MESSAGE_BYTES:
            raise ValueError("Выберите непустой файл .eml в пределах лимита входящих писем.")
        trial["filename"] = upload.name
        return enqueue("analysis.group_trial", {"configuration": config, "trial": trial,
                       "upload": base64.b64encode(upload.read()).decode()}, key, max_attempts=1)
    from pipeline.grouped_detection import worker_kind
    message = get_object_or_404(Message.objects.select_related("content"), pk=identifier)
    if not message.content_id or message.status not in {"ANALYZED", "PARTIAL"}:
        raise ValueError("У письма ещё нет сохранённого анализа.")
    from records.models import Incident
    incident = Incident.objects.filter(message=message).only("risk", "policy_hits").first()
    trial.update(sender=message.sender, recipients=message.recipients, subject=message.subject,
                 baseline={"incident": bool(incident and any(h.get("active") for h in incident.policy_hits)),
                           "exists": incident is not None, "risk": incident.risk if incident else 0})
    from records.models import Attachment
    attachments = list(Attachment.objects.filter(message=message).order_by("pk"))
    config = {**config, "attachment_ocr": {row.pk: row.details for row in attachments}}
    trial["extraction"] = [{"document": row.name, "status": row.status, "chars": len(row.text)}
                           for row in attachments]
    body_length = message.content.analysis.get("semantic_body_length")
    if type(body_length) is not int or not 0 <= body_length <= len(message.content.text):
        raise ValueError("Для этого письма сначала выполните повторный анализ: граница тела не сохранена.")
    parts = [("subject", "", message.subject), ("body", "", message.content.text[:body_length]),
             *((row.pk, row.name, row.text) for row in attachments)]
    trial["sources"] = [{"document": "Тема" if key == "subject" else "Тело письма" if key == "body" else name,
                         "chars": len(content)} for key, name, content in parts]
    return enqueue(worker_kind(config), {"configuration": config, "trial": trial,
                   "parts": parts,
                   "references": message.content.analysis.get("findings", [])}, key, max_attempts=1)


def group_rows(category):
    if not category.pk:
        return []
    return [{"id": r.pk, "title": r.title or r.kind, "kind": r.kind, "enabled": r.enabled}
            for r in CategoryRule.objects.filter(category=category).order_by("priority", "pk")]


def initial_groups(category, rows):
    if category.pk == OFFICE_CATEGORY:
        return threat_groups(category.combination, rows)
    initial = category.combination.get("groups")
    if initial is None:
        group = {"title": "Правила категории", "mode": category.match_mode,
                 "rules": [r["id"] for r in rows]}
        if category.pk:
            group["scope"] = "document"
        if category.match_mode == "priority":
            group.update({key: category.combination.get(key) for key in PRIORITY_KEYS})
        initial = [group] if rows else []
    return initial


def parse_groups(raw):
    if not raw or not raw.strip():
        raise ValueError("Настройки групп не переданы. Обновите страницу и повторите действие.")
    try:
        groups = json.loads(raw)
        json.dumps(groups, allow_nan=False)
        return groups
    except (ValueError, RecursionError) as exc:
        raise ValueError("Не удалось прочитать настройки групп. Обновите страницу и повторите действие.") from exc


def validate_group_submission(category, submitted, rows):
    threat = category.pk == OFFICE_CATEGORY
    allowed = {r["id"] for r in rows}
    enabled = {r["id"] for r in rows if r["enabled"]}
    if not threat and submitted == [] and not enabled:
        return []
    groups = (validate_threat_groups(submitted, rows) if threat
              else validate_groups(submitted, allowed, enabled_ids=enabled))
    if enabled - {identifier for group in groups for identifier in group["rules"]}:
        raise ValueError("Распределите все включённые правила по группам.")
    return groups


def group_editor_context(request, category, initial=None, rows=None):
    rows = group_rows(category) if rows is None else rows
    threat = category.pk == OFFICE_CATEGORY
    from pipeline.llm_control import configuration, active
    options = configuration()
    model = options["model"] if active(options) else ""
    # Invalid POSTs must never supply a malformed structure to the JS editor.
    valid_shape = isinstance(initial, list) and len(initial) <= 24 and all(
        isinstance(g, dict) and isinstance(g.get("title"), str)
        and g.get("mode") in ("any", "all", "priority")
        and isinstance(g.get("rules"), list) and all(isinstance(k, str) for k in g["rules"])
        for g in initial)
    if threat and valid_shape:
        valid_shape = [g.get("role") for g in initial] == ["context", "neural"]
    if not valid_shape:
        initial = initial_groups(category, rows)
    return {
        "initial_groups": initial, "threat": threat, "llm_model": model,
        "initial_groups_json": json.dumps(initial, ensure_ascii=False),
        "rules_json": json.dumps(rows, ensure_ascii=False),
        "messages": Message.objects.filter(status__in=("ANALYZED", "PARTIAL")).only("id", "subject").order_by("-created_at")[:50]
                    if request.user.has_perm("identity.view_originals") else (),
        "selected_message": request.POST.get("message", request.GET.get("message", "")),
        "has_group_trial": bool(category.pk),
    }


@require_http_methods(["GET", "POST"])
def group_editor(request, category_id):
    """Compatibility endpoint for existing links and previously opened forms."""
    if not request.user.has_perm("identity.administer"):
        return HttpResponseForbidden("Недостаточно прав")
    category = get_object_or_404(Category, pk=category_id, mode__in=("custom", "rules", "ml"))
    if request.method == "GET":
        from django.urls import reverse
        from urllib.parse import urlencode
        params = {"edit": "1", "tab": "groups"}
        if request.GET.get("message"):
            params["message"] = request.GET["message"]
        return redirect(reverse("category-detail", kwargs={"category_id": category.pk}) + "?" + urlencode(params))
    error = ""
    initial = None
    try:
        action = request.POST.get("action")
        if action not in {"trial", "save"}:
            raise ValueError("Выберите сохранение или пробный прогон.")
        submitted = parse_groups(request.POST.get("groups"))
        with transaction.atomic():
            category = Category.objects.select_for_update().get(pk=category.pk, mode__in=("custom", "rules", "ml"))
            groups = validate_group_submission(category, submitted, group_rows(category))
            initial = groups
            if action == "trial":
                if not request.user.has_perm("identity.view_originals"):
                    return HttpResponseForbidden("Недостаточно прав")
                trial = start_trial(request, category, groups)
                return redirect("category-group-trial", category_id=category.pk, job_id=trial.pk)
            category.match_mode = "any"
            category.combination = {"groups": groups}
            category.save(update_fields=["match_mode", "combination"])
            Audit.objects.create(actor=request.user.pk, action="category_groups_update", target=category.pk)
        return redirect("categories-page")
    except (ValueError, KeyError, TypeError) as exc:
        error = str(exc)
    return render(request, "policy_engine/group_editor.html", {
        "category": category, "error": error, **group_editor_context(request, category, initial),
    }, status=400)


@require_http_methods(["GET"])
def group_trial(request, category_id, job_id):
    if not (request.user.has_perm("identity.administer") and request.user.has_perm("identity.view_originals")):
        return HttpResponseForbidden("Недостаточно прав")
    job = get_object_or_404(WorkItem, pk=job_id, payload__trial__category_id=category_id,
                           payload__trial__owner=str(request.user.pk))
    if job.output.get("next_job"):
        return redirect("category-group-trial", category_id=category_id, job_id=job.output["next_job"])
    from policy_engine.trial_presentation import trace_sections
    trial = job.payload["trial"]
    return render(request, "policy_engine/group_trial.html", {"category_id": category_id, "job": job,
                  "trial": trial, "sections": trace_sections(job.output.get("trace", [])),
                  "output": job.output, "extraction": job.payload["trial"].get("extraction", []),
                  "baseline": job.payload["trial"].get("baseline")})
