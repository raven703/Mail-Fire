"""Native analyst workspace and transactional investigation actions."""

from email.utils import getaddresses, parsedate_to_datetime
from uuid import uuid4

from django import forms
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, CharField, Exists, OuterRef, Q, Subquery, JSONField, When
from django.db.models.functions import Cast
from django.http import FileResponse, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from identity.models import User
from policy_engine.service import EvidenceUnavailable, request_evaluation
from records.list_performance import list_workspace, list_template, WorkspacePaginator
from records.models import Address, Attachment, Audit, Category, Comment, Incident, MailEvent, Message, Policy, ReadReceipt
from records.search_terms import search_conditions
from records.ui_filters import filter_dates, list_period, pagination_query, resolve_period, date_sort, column_sort

OPEN_STATUSES = ("NEW", "ASSIGNED", "REVIEW", "REOPENED")
HIGH_RISK = 70
MEDIUM_RISK = 40
STATUS_LABELS = {
    "NEW": "Новый", "ASSIGNED": "Назначен", "REVIEW": "На проверке", "CONFIRMED": "Подтверждён",
    "FALSE_POSITIVE": "Ложное срабатывание", "CLOSED": "Закрыт", "REOPENED": "Переоткрыт",
}
STATUSES = tuple(STATUS_LABELS)
KEEP_ASSIGNEE = object()


def severity(risk):
    return "HIGH" if risk >= HIGH_RISK else "MEDIUM" if risk >= MEDIUM_RISK else "LOW"


def categories_found(incident):
    return list(dict.fromkeys(finding["category"] for finding in incident.findings or [] if finding.get("category")))


def policy_label(incident):
    names = [hit["name"] for hit in incident.policy_hits or [] if hit.get("active") and hit.get("name")]
    return ", ".join(dict.fromkeys(names)) or ("Нет действующих совпадений" if incident.policy_hits else (incident.policy.name if incident.policy else "—"))


class InvestigationForm(forms.Form):
    status = forms.ChoiceField(choices=STATUS_LABELS.items(), label="Статус расследования")
    assignee = forms.ModelChoiceField(queryset=User.objects.none(), required=False, label="Аналитик")
    comment = forms.CharField(max_length=10000, required=False, widget=forms.Textarea, label="Комментарий")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = User.objects.filter(is_active=True, role__in=["admin", "analyst"]).order_by("username")


def access(request, *, write=False, originals=False):
    if not request.user.is_authenticated:
        return redirect("login-page")
    permission = "identity.view_originals" if originals else "identity.investigate" if write else "identity.access_mice"
    if not request.user.has_perm(permission):
        return HttpResponseForbidden("Недостаточно прав")
    return None


@transaction.atomic
def update_investigation(actor, incident_id, *, status=None, assignee=KEEP_ASSIGNEE, comment="", claim=False):
    actor = User.objects.select_for_update().get(pk=actor.pk)
    if not actor.has_perm("identity.investigate"):
        raise PermissionError("Недостаточно прав")
    if (status is not None and status not in STATUSES) or len(comment) > 10000:
        raise ValueError("Некорректное решение")
    row = Incident.objects.select_for_update().get(pk=incident_id)
    if claim:
        if row.status not in OPEN_STATUSES:
            raise ValueError("Инцидент уже завершён.")
        if row.assignee_ref_id not in (None, actor.pk):
            raise ValueError("Инцидент уже взят другим аналитиком.")
        if row.assignee_ref_id == actor.pk and row.status == "REVIEW":
            return row
        assignee, status = actor, "REVIEW"
    if assignee is not KEEP_ASSIGNEE and assignee is not None:
        target = User.objects.select_for_update().get(pk=assignee.pk)
        if not target.is_active or target.role not in {"admin", "analyst"}:
            raise ValueError("Выберите действующего аналитика")
    before = {"status": row.status, "assignee": row.assignee_ref_id}
    if status is not None:
        row.status = status
    if assignee is not KEEP_ASSIGNEE:
        row.assignee_ref_id = assignee.pk if assignee else None
    row.save(update_fields=["status", "assignee_ref"])
    if comment.strip():
        Comment.objects.create(incident=row, account_id=actor.pk, text=comment.strip())
    Audit.objects.create(
        actor=actor.pk, action="incident_decision", target=row.pk,
        details={"before": before, "status": row.status, "assignee": row.assignee_ref_id},
    )
    return row


@require_GET
@list_workspace
def incidents(request):
    error = access(request)
    if error is not None:
        return error
    resolve_period(request)
    related_message_id = request.GET.get("message_id", "").strip()
    if related_message_id:
        get_object_or_404(Message.objects.only("pk"), pk=related_message_id)
    my_work = request.GET.get("scope") == "mine"
    if my_work and not request.user.has_perm("identity.investigate"):
        return HttpResponseForbidden("Недостаточно прав")
    rows = Incident.objects.select_related("message", "assignee_ref", "policy", "event").defer(
        "message__headers", "message__error", "event__envelope", "findings",
    )
    if related_message_id:
        rows = rows.filter(message_id=related_message_id)
    elif (not my_work and request.GET.get("contact") and request.GET.get("mail_period") == "1"
          and request.user.has_perm("identity.view_originals")):
        # Card totals count incidents on the selected mail, including late decisions.
        mail = filter_dates(Message.objects.all(), list_period(request.GET), now=getattr(request, "mice_list_now", None))
        rows = rows.filter(message_id__in=mail.values("pk"))
    elif not my_work:
        rows = filter_dates(rows, list_period(request.GET), now=getattr(request, "mice_list_now", None))
    query, status, assignee = (request.GET.get(key, "").strip()[:500] for key in ("q", "status", "assignee"))
    bands = {"high": Q(risk__gte=HIGH_RISK), "medium": Q(risk__gte=MEDIUM_RISK, risk__lt=HIGH_RISK),
             "low": Q(risk__lt=MEDIUM_RISK)}
    if request.GET.get("severity") in bands:
        rows = rows.filter(bands[request.GET["severity"]])
    selected_categories = request.GET.getlist("category")[:100]
    if selected_categories:
        criteria = Q()
        for category in selected_categories:
            criteria |= (Q(policy_hits__contains=[{"active": True, "findings": [{"category": category}]}]) |
                         Q(policy_hits=[], findings__contains=[{"category": category}]))
        rows = rows.filter(criteria)
    policy = request.GET.get("policy", "").strip()[:200]
    if policy:
        comparison = "= %s" if request.GET.get("policy_exact") == "1" else "ILIKE %s"
        value = policy if request.GET.get("policy_exact") == "1" else "%" + policy.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        matches = Incident.objects.extra(where=[
            "EXISTS (SELECT 1 FROM jsonb_array_elements(CASE jsonb_typeof(incidents.policy_hits) WHEN 'array' THEN incidents.policy_hits ELSE '[]'::jsonb END) AS hit WHERE hit->>'active' = 'true' AND hit->>'name' " + comparison + ")",
        ], params=[value])
        rows = rows.filter(pk__in=matches.values("pk"))
    originals = request.user.has_perm("identity.view_originals")
    for negative, term, pattern in search_conditions(query):
        if pattern and originals:
            rows = rows.alias(recipient_search=Cast("message__recipients", CharField())).exclude(
                Q(message__sender__iregex=pattern) | Q(recipient_search__iregex=pattern))
            continue
        criteria = Q(pk=term) | Q(message_id=term) | Q(policy__name__unicode_icontains=term)
        number = term.upper().removeprefix("INC-")
        if number.isascii() and number.isdecimal() and len(number) <= 19 and 0 < int(number) <= 2**63 - 1:
            criteria |= Q(number=int(number))
        if request.user.has_perm("identity.view_originals"):
            criteria |= Q(message__subject__unicode_icontains=term) | Q(message__sender__unicode_icontains=term)
            if negative:
                rows = rows.alias(recipient_search=Cast("message__recipients", CharField()))
                criteria |= Q(recipient_search__unicode_icontains=term)
        rows = rows.exclude(criteria) if negative else rows.filter(criteria)
    if my_work:
        status, assignee = "open", "me"
    if status == "open" or ("status" not in request.GET and not related_message_id):
        rows = rows.filter(status__in=OPEN_STATUSES)
    elif status:
        rows = rows.filter(status=status)
    events = MailEvent.objects.all()
    for key in ("direction", "source"):
        if request.GET.get(key):
            events = events.filter(**{key: request.GET[key]})
    if request.GET.get("direction") or request.GET.get("source"):
        rows = rows.filter(message_id__in=events.values("message_id"))
    if request.GET.getlist("contact") and request.user.has_perm("identity.view_originals"):
        from records.communications import contacts, message_ids
        addresses = contacts(request.GET.getlist("contact"))
        peers = contacts(request.GET.getlist("peer"))
        rows = rows.filter(message_id__in=message_ids(addresses, peers))
    if request.user.has_perm("identity.view_originals"):
        if request.GET.get("sender"):
            rows = rows.filter(message__sender__unicode_icontains=request.GET["sender"])
        if request.GET.get("recipient"):
            rows = rows.alias(recipient_search=Cast("message__recipients", CharField())).filter(
                recipient_search__unicode_icontains=request.GET["recipient"][:200],
            )
    if assignee == "me":
        rows = rows.filter(assignee_ref_id=request.user.pk)
    elif assignee == "unassigned":
        rows = rows.filter(assignee_ref__isnull=True)
    elif assignee:
        rows = rows.filter(assignee_ref__username__unicode_icontains=assignee)
    sort = {"date": "created_at", "risk": "risk"}.get(request.GET.get("sort"), "created_at")
    if request.GET.get("sort") == "subject" and request.user.has_perm("identity.view_originals"):
        sort = "message__subject"
    if request.GET.get("sort") == "sender" and request.user.has_perm("identity.view_originals"):
        sort = "message__sender"
    from policy_engine.models import Evaluation
    latest = Evaluation.objects.filter(analysis__message_id=OuterRef("message_id")).order_by("-job__created_at", "-created_at", "-pk")
    assessment = Subquery(latest.values("settings_snapshot__incident_assessment__incomplete")[:1], output_field=JSONField())
    if getattr(request, "mice_list_projection", False):
        from records.workspace_summary import valid_summaries
        summary = valid_summaries().filter(message_id=OuterRef("message_id"))
        assessment = Case(
            When(Exists(summary), then=Subquery(summary.values("assessment_incomplete")[:1])),
            default=assessment, output_field=JSONField())
    rows = rows.annotate(is_read=Exists(ReadReceipt.objects.filter(
        user=request.user, incident_id=OuterRef("pk"))), assessment_incomplete=assessment)
    rows = rows.order_by(("" if request.GET.get("order") == "asc" else "-") + sort, "pk")
    page = WorkspacePaginator(rows, 50, request=request).get_page(request.GET.get("page"))
    can_edit = request.user.has_perm("identity.investigate")
    for row in page:
        row.can_claim = can_edit and row.status in OPEN_STATUSES and row.assignee_ref_id in (None, request.user.pk) and not (row.assignee_ref_id == request.user.pk and row.status == "REVIEW")
        row.severity = severity(row.risk)
        row.risk_provisional = row.message.status != "ANALYZED" or row.assessment_incomplete is True
        row.policy_label = policy_label(row)
        row.status_label = STATUS_LABELS.get(row.status, row.status)
        row.sender_name = row.message.sender.split("@", 1)[0]
    return render(request, list_template(request, "records/incidents.html", "records/_incident_results.html"), {
        "page": page, "statuses": STATUS_LABELS.items(), "query": query, "my_work": my_work,
        "related_message_id": related_message_id,
        "date_sort": date_sort(request.GET), "risk_sort": column_sort(request.GET, "risk"), "subject_sort": column_sort(request.GET, "subject"), "sender_sort": column_sort(request.GET, "sender"), "claim_notice": None if (getattr(request, "mice_prefetch", False) or getattr(request, "mice_list_live", False)) else request.session.pop("incident_claim_notice", None),
        "claim_query": request.GET.urlencode(),
        "selected_status": status, "selected_assignee": assignee, "pagination_query": pagination_query(request.GET),
        "categories": Category.objects.filter(Q(active=True) | Q(pk__in=selected_categories)).exclude(mode="label").order_by("name"), "selected_categories": selected_categories,
        "policy_options": Policy.objects.order_by("name").values_list("name", flat=True).distinct(),
        "sources": MailEvent.objects.values_list("source", flat=True).distinct().order_by("source"),
    })



@require_POST
def claim_incidents(request):
    error = access(request, write=True)
    if error is not None:
        return error
    single = request.POST.get("single_incident")
    identifiers = [single] if single else list(dict.fromkeys(request.POST.getlist("incident_ids")))
    if not identifiers or len(identifiers) > 50 or any(not value or len(value) > 36 for value in identifiers):
        request.session["incident_claim_notice"] = {"error": "Выберите от 1 до 50 инцидентов."}
    else:
        claimed = skipped = 0
        for incident_id in sorted(identifiers):
            try:
                update_investigation(request.user, incident_id, claim=True)
            except PermissionError:
                return HttpResponseForbidden("Недостаточно прав")
            except (ValueError, Incident.DoesNotExist):
                skipped += 1
            else:
                claimed += 1
        request.session["incident_claim_notice"] = {"claimed": claimed, "skipped": skipped}
    url = reverse("incidents-page")
    return redirect(url + ("?" + request.GET.urlencode() if request.GET else ""))


@require_GET
def my_work_count(request):
    error = access(request, write=True)
    if error is not None:
        return error
    count = Incident.objects.filter(assignee_ref_id=request.user.pk, status__in=OPEN_STATUSES).count()
    response = HttpResponse(str(count), content_type="text/plain")
    response["Cache-Control"] = "private, no-store"
    return response


@require_http_methods(["GET", "POST"])
def incident_detail(request, incident_id):
    error = access(request, write=request.method == "POST")
    if error is not None:
        return error
    row = get_object_or_404(Incident.objects.select_related("message", "assignee_ref", "policy", "event"), pk=incident_id)
    if request.method == "GET":
        ReadReceipt.objects.get_or_create(user=request.user, incident=row)
    from records.category_picker import LabelForm
    from records.incident_training import save_incident_example

    training_action = request.method == "POST" and request.POST.get("action") == "training_example"
    training_form = None
    can_train = request.user.has_perm("identity.investigate") and request.user.has_perm("identity.view_originals")
    if can_train and (training_action or request.GET.get("training") == "1"):
        training_form = LabelForm(request.POST if training_action else None,
                                            initial={"labels": ["NORMAL"] if row.status == "FALSE_POSITIVE" else categories_found(row)[:20],
                                                     "approved": True})
    editing = request.POST.get("action") if request.method == "POST" else request.GET.get("edit")
    form = None
    can_edit = request.user.has_perm("identity.investigate")
    if can_edit and editing in {"assignee", "decision"}:
        form = InvestigationForm(
            request.POST if request.method == "POST" else None,
            initial={"status": row.status, "assignee": row.assignee_ref_id or request.user.pk},
        )
        for field in (("status", "comment") if editing == "assignee" else ("assignee",)):
            form.fields.pop(field)
    claim_error = None
    if request.method == "POST" and editing == "claim":
        try:
            update_investigation(request.user, row.pk, claim=True)
        except PermissionError:
            return HttpResponseForbidden("Недостаточно прав")
        except ValueError as exc:
            claim_error = str(exc)
            row.refresh_from_db()
        else:
            return redirect("incident-detail", incident_id=row.pk)
    elif training_action:
        if training_form is None:
            return HttpResponseForbidden("Нет доступа к содержимому письма")
        if training_form.is_valid():
            try:
                save_incident_example(request.user, row.pk, **training_form.cleaned_data)
            except (ValueError, PermissionError) as exc:
                training_form.add_error(None, str(exc))
            else:
                return redirect("incident-detail", incident_id=row.pk)
    elif request.method == "POST" and form is not None and form.is_valid():
        try:
            update_investigation(request.user, row.pk, **form.cleaned_data)
        except PermissionError:
            return HttpResponseForbidden("Недостаточно прав")
        except (ValueError, User.DoesNotExist) as exc:
            form.add_error(None, str(exc))
        else:
            return redirect("incident-detail", incident_id=row.pk)
    from policy_engine.templatetags.evidence_history import current_policy_evaluation
    from records.incident_presentation import incident_overview
    from records.processing_status import attachment_reason, describe, latest_jobs
    can_view_originals = request.user.has_perm("identity.view_originals")
    from records.dlp_completeness import cycle_states
    processing = describe(row.message, latest_jobs([row.message]).get(row.message_id),
                          cycle_states([row.message]).get(row.message_id))
    incident_attachments = []
    evaluation = None
    if can_view_originals:
        if not processing["previous_evidence"]:
            evaluation = current_policy_evaluation(row.message)
        incident_attachments = list(Attachment.objects.filter(message_id=row.message_id).only(
            "id", "name", "status", "details",
        ).order_by("created_at", "pk"))
        for attachment in incident_attachments:
            attachment.processing_reason = attachment_reason(attachment)
        Audit.objects.create(actor=request.user.pk, action="view_message", target=row.message_id)
    from policy_engine.models import Evaluation
    from records.incident_presentation import assessment_history
    entries = list(Evaluation.objects.filter(analysis__message_id=row.message_id).select_related("analysis").order_by(
        "-job__created_at", "-created_at")[:20])
    risk_history = assessment_history(entries)
    if can_view_originals:
        from policy_engine.trial_presentation import trace_sections
        from records.analysis_presentation import evaluation_analysis
        from policy_engine.evidence_presentation import configuration_labels
        for item, entry in zip(risk_history, entries):
            saved = evaluation_analysis(entry)
            item.update(analysis=saved, analysis_id=str(entry.analysis_id),
                        decisions=entry.decisions,
                        sections=trace_sections(saved.get("grouped_detection", {}).get("trace", []),
                                                configuration_labels(saved)[0]))
    latest_assessment = risk_history[0] if risk_history else {}
    risk_provisional = (processing["state"] not in {"ANALYZED", "EXCLUDED"} or
                        latest_assessment.get("incomplete", False) or
                        bool(risk_history and not evaluation and can_view_originals))
    grouped_trace = []
    incident_analysis = evaluation_analysis(entries[0]) if entries and can_view_originals else {}
    if can_view_originals and entries:
        from policy_engine.trial_presentation import trace_sections
        grouped_trace = risk_history[0]["sections"]
    from records.ueba_views import message_context
    return render(request, "records/incident.html", {
        "ueba_signals": message_context(row.message) if can_view_originals else [],
        "risk_history": risk_history,
        "latest_assessment": latest_assessment, "risk_provisional": risk_provisional,
        "grouped_trace": grouped_trace,
        "incident_analysis": incident_analysis,
        "incident_analysis_id": str(entries[0].analysis_id) if entries and can_view_originals else "",
        "incident_analysis_date": entries[0].created_at if entries and can_view_originals else None,
        "overview": incident_overview(row),
        "policy_evaluation_current": bool(evaluation and evaluation.decisions),
        "processing": processing,
        "reader_headers": message_reader_headers(row.message, directory=True) if can_view_originals else {},
        "message_delivery": MailEvent.objects.filter(message_id=row.message_id).order_by("created_at", "pk").first(),
        "incident_attachments": incident_attachments,
        "incident": row, "form": form, "editing": editing, "can_edit": can_edit,
        "claim_error": claim_error,
        "can_claim": can_edit and row.status in OPEN_STATUSES and row.assignee_ref_id in (None, request.user.pk) and not (row.assignee_ref_id == request.user.pk and row.status == "REVIEW"),
        "severity": severity(row.risk), "policy_label": policy_label(row),
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "training_form": training_form, "can_train": can_train,
        "comments": Comment.objects.filter(incident=row).select_related("account").order_by("created_at"),
        "history": Audit.objects.filter(target=row.pk).order_by("-created_at")[:100],
    }, status=400 if request.method == "POST" else 200)


def directory_contacts(message):
    """Match catalog identities by exact address; ambiguous records show no identity."""
    from django.db.models.functions import Lower

    sender = message.sender
    recipients = [value for value in (message.recipients or []) if isinstance(value, str)]
    candidates = {email.strip().lower() for email in (sender, *recipients) if email and "@" in email}
    matches = {}
    if candidates:
        rows = Address.objects.annotate(canonical=Lower("email")).filter(canonical__in=candidates)
        for key, name, department in rows.values_list("canonical", "identity__name", "identity__department"):
            matches[key] = (name, department) if key not in matches and name else ("", "")
    def contact(address):
        name, department = matches.get(address.strip().lower(), ("", ""))
        return {"address": address, "name": name, "department": department}
    return contact(sender or ""), [contact(address) for address in recipients]


def message_reader_headers(message, *, directory=False):
    """Use stored message headers, never receipt time as a sent timestamp."""
    headers = message.headers if isinstance(message.headers, dict) else {}

    def header(name):
        for key, value in headers.items():
            if str(key).casefold() == name:
                if isinstance(value, str):
                    return value.strip()
                if isinstance(value, (list, tuple)):
                    return ", ".join(item.strip() for item in value if isinstance(item, str) and item.strip())
        return ""

    date_header = header("date")
    sent = ""
    if date_header:
        try:
            stamp = parsedate_to_datetime(date_header)
            sent = stamp.strftime("%d.%m.%Y %H:%M:%S")
            offset = stamp.strftime("%z")
            sent += " (UTC" + offset[:3] + ":" + offset[3:] + ")" if offset else " (часовой пояс не указан)"
        except (ValueError, TypeError, OverflowError):
            pass
    to_header = header("to")
    recipients = [address for _, address in getaddresses([to_header]) if address] if to_header else []
    if not recipients:
        recipients = list(getattr(message, "recipients", []) or [])
    to_preview = "; ".join(recipients[:2] if len(recipients) > 4 else recipients)
    if len(recipients) > 4:
        to_preview += f"; (+{len(recipients) - 2})"
    sender_contact, recipient_contacts = directory_contacts(message) if directory else ({}, [])
    return {
        "sender_contact": sender_contact, "recipient_contacts": recipient_contacts,
        "from": header("from") or message.sender,
        "to": to_header,
        "to_preview": to_preview,
        "cc": header("cc"),
        "bcc": header("bcc"),
        "sent": sent,
        "date_invalid": bool(date_header and not sent),
    }


@require_http_methods(["GET", "POST"])
def message_detail(request, message_id):
    error = access(request, write=request.method == "POST")
    if error is not None:
        return error
    row = get_object_or_404(Message.objects.select_related("content"), pk=message_id)
    from records.category_picker import LabelForm
    from records.message_training import save_message_example

    training_action = request.method == "POST" and request.POST.get("action") == "training_example"
    can_train = request.user.has_perm("identity.investigate") and request.user.has_perm("identity.view_originals")
    training_form = None
    if can_train and (training_action or request.GET.get("training") == "1"):
        training_form = LabelForm(request.POST if training_action else None, initial={"approved": True})
    if request.method == "GET":
        ReadReceipt.objects.get_or_create(user=request.user, message=row)
    error_text = None
    if training_action:
        if training_form is None:
            return HttpResponseForbidden("Нет доступа к содержимому письма")
        if training_form.is_valid():
            try:
                save_message_example(request.user, row.pk, **training_form.cleaned_data)
            except (ValueError, PermissionError) as exc:
                training_form.add_error(None, str(exc))
            else:
                return redirect("messages-page")
    elif request.method == "POST":
        try:
            with transaction.atomic():
                request_evaluation(row.pk, "workspace:" + uuid4().hex)
                Audit.objects.create(actor=request.user.pk, action="policy_reevaluate", target=row.pk)
        except EvidenceUnavailable as exc:
            error_text = str(exc)
        else:
            return redirect("message-detail", message_id=row.pk)
    Audit.objects.create(actor=request.user.pk, action="view_message", target=row.pk)
    from records.processing_status import attachment_reason, describe, latest_jobs
    from records.dlp_completeness import cycle_states
    processing = describe(row, latest_jobs([row]).get(row.pk), cycle_states([row]).get(row.pk))
    attachments = list(Attachment.objects.filter(message=row).select_related("blob_sha_ref").only(
        "id", "name", "mime", "status", "details", "blob_sha_ref__size", "pixel_sha256", "image_phash",
    ).order_by("created_at", "pk")) if request.user.has_perm("identity.view_originals") else []
    from records.image_statistics import attach_statistics
    attach_statistics(attachments)
    for attachment in attachments:
        attachment.processing_reason = attachment_reason(attachment)
    from records.thread_presentation import conversation_context
    from records.ueba_views import message_context
    return render(request, "records/message.html", {
        "ueba_signals": message_context(row) if request.user.has_perm("identity.view_originals") else [],
        **conversation_context(request, row),
        "processing": processing,
        "message": row, "events": MailEvent.objects.filter(message=row).order_by("created_at"),
        "message_delivery": MailEvent.objects.filter(message=row).order_by("created_at", "pk").first(),
        "reader_headers": message_reader_headers(row, directory=True) if request.user.has_perm("identity.view_originals") else {},
        "history": Audit.objects.filter(target=row.pk).order_by("-created_at")[:100],
        "incidents": Incident.objects.filter(message=row).select_related("policy").only(
            "id", "number", "risk", "status", "policy__name", "policy_hits",
        ).order_by("-created_at"),
        "error": error_text,
        "can_train": can_train,
        "training_form": training_form,
        "training_available": bool(row.content and len(row.content.text.strip()) >= 10),
        "reanalysis_token": uuid4().hex,
        "attachments": attachments,
    }, status=409 if error_text else 400 if training_action else 200)


@require_GET
def original_message(request, message_id):
    error = access(request, originals=True)
    if error is not None:
        return error
    from io import BytesIO

    row = get_object_or_404(Message.objects.select_related("original_sha_ref"), pk=message_id)
    Audit.objects.create(actor=request.user.pk, action="download_original", target=row.pk)
    response = FileResponse(
        BytesIO(bytes(row.original_sha_ref.data)), as_attachment=True,
        filename=f"message-{row.pk}.{row.format}", content_type="application/octet-stream",
    )
    response["Cache-Control"] = "no-store"
    return response
