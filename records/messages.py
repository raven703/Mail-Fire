"""Message and delivery-import workspace, with content gated independently."""

from uuid import uuid4

from django.contrib.postgres.search import SearchQuery, SearchVector
from django.core.paginator import Paginator
from django.db.models import CharField, Count, Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from records.list_performance import list_workspace, list_template, WorkspacePaginator
from records.processing_status import describe, latest_jobs
from records.dlp_completeness import LIMITED_LABEL, cycle_states
from records.models import Attachment, Content, ImportRecord, Incident, MailEvent, Message, ReadReceipt
from records.search_terms import search_conditions
from records.ui_filters import filter_dates, list_period, pagination_query, resolve_period, date_sort, column_sort
from records.workspace import HIGH_RISK, MEDIUM_RISK, access, severity


def with_incident_risk(rows):
    risks = Incident.objects.filter(message_id=OuterRef("pk")).order_by("-risk", "pk").values("risk")
    return rows.annotate(incident_risk=Subquery(risks[:1]))


def populate_status(rows, *, use_summary=False):
    """Same bounded batch presentation; dirty rows always use exact logic."""
    rows = list(rows)
    if use_summary:
        from records.workspace_summary import valid_summaries
        summaries = {item.message_id: item for item in valid_summaries().filter(
            message_id__in=[row.pk for row in rows])}
        pending = []
        for row in rows:
            summary = summaries.get(row.pk)
            if summary is None:
                pending.append(row)
                continue
            row.processing = summary.processing
            row.attachment_count = summary.attachment_count
            row.incident_count = summary.incident_count
            row.severity = severity(row.incident_risk) if row.incident_risk is not None else ""
        rows = pending
    if not rows:
        return
    identifiers = [row.pk for row in rows]
    counts = {}
    for model, key in ((Attachment, "attachment_count"), (Incident, "incident_count")):
        for item in model.objects.filter(message_id__in=identifiers).values("message_id").annotate(total=Count("pk")):
            counts.setdefault(item["message_id"], {})[key] = item["total"]
    jobs, cycles = latest_jobs(rows), cycle_states(rows)
    for row in rows:
        row.processing = describe(row, jobs.get(row.pk), cycles.get(row.pk))
        row.attachment_count = counts.get(row.pk, {}).get("attachment_count", 0)
        row.incident_count = counts.get(row.pk, {}).get("incident_count", 0)
        row.severity = severity(row.incident_risk) if row.incident_risk is not None else ""


@never_cache
@require_GET
def message_statuses(request):
    error = access(request)
    if error is not None:
        return error
    identifiers = request.GET.getlist("id")
    if len(identifiers) > 50 or any(not key or len(key) > 36 for key in identifiers):
        return JsonResponse({"error": "invalid_ids"}, status=400)
    if not identifiers:
        return JsonResponse({"rows": {}})
    # No subject, content, recipients, headers, raw errors or job payload.
    rows = list(with_incident_risk(Message.objects.only("id", "status", "content_id"))
                .filter(pk__in=set(identifiers)))
    populate_status(rows)
    return JsonResponse({"rows": {row.pk: {
        "state": row.processing["state"], "label": row.processing["label"], "kind": row.processing["kind"],
        "reason": row.processing["reason"] if (row.processing["state"] != "PARTIAL"
                                                or row.processing["label"] == LIMITED_LABEL) else "",
        "severity": row.severity, "risk": row.incident_risk,
        "attachments": row.attachment_count, "incidents": row.incident_count,
    } for row in rows}})


def filtered_messages(request):
    """Shared list query for display and explicitly selected filter scope."""
    resolve_period(request)
    rows = filter_dates(Message.objects.defer("headers", "error"), list_period(request.GET), now=getattr(request, "mice_list_now", None))
    rows = with_incident_risk(rows).annotate(is_read=Exists(
        ReadReceipt.objects.filter(user=request.user, message_id=OuterRef("pk"))))
    events = MailEvent.objects.all()
    direction, source = request.GET.get("direction", ""), request.GET.get("source", "")
    if direction:
        events = events.filter(direction=direction)
    if source in {"eml", "msg"}:
        rows = rows.filter(format=source)
    elif source:
        events = events.filter(source=source)
    if direction or source and source not in {"eml", "msg"}:
        rows = rows.filter(pk__in=events.values("message_id"))
    if request.GET.getlist("contact") and request.user.has_perm("identity.view_originals"):
        from records.communications import contacts, message_ids
        addresses = contacts(request.GET.getlist("contact"))
        peers = contacts(request.GET.getlist("peer"))
        rows = rows.filter(pk__in=message_ids(addresses, peers, request.GET.get("contact_side")))
    if request.GET.get("ueba_profile"):
        from records.ueba_views import profile_message_ids
        rows = rows.filter(pk__in=profile_message_ids(request))
    query, status = request.GET.get("q", "").strip()[:500], request.GET.get("status", "")
    originals = request.user.has_perm("identity.view_originals")
    for negative, term, pattern in search_conditions(query):
        if pattern and originals:
            rows = rows.alias(recipient_search=Cast("recipients", CharField())).exclude(
                Q(sender__iregex=pattern) | Q(recipient_search__iregex=pattern))
            continue
        criteria = Q(pk=term)
        if request.user.has_perm("identity.view_originals"):
            rows = rows.alias(recipient_search=Cast("recipients", CharField()), header_search=Cast("headers", CharField()))
            content = Content.objects.alias(fts=SearchVector("text", config="simple")).filter(
                Q(text__unicode_icontains=term) | (Q() if negative else Q(fts=SearchQuery(term, config="simple"))),
            )
            criteria |= (Q(subject__unicode_icontains=term) | Q(sender__unicode_icontains=term) | Q(recipient_search__unicode_icontains=term)
                         | Q(header_search__unicode_icontains=term) | Q(content_id__in=content.values("pk"))
                         | Q(pk__in=Attachment.objects.filter(
                             Q(name__unicode_icontains=term) | Q(text__unicode_icontains=term)
                         ).values("message_id")))
        rows = rows.exclude(criteria) if negative else rows.filter(criteria)
    for parameter, model in (("attachments", Attachment), ("incidents", Incident)):
        value = request.GET.get(parameter)
        identifiers = model.objects.values("message_id")
        if value == "yes":
            rows = rows.filter(pk__in=identifiers)
        elif value == "no":
            rows = rows.exclude(pk__in=identifiers)
    mime = request.GET.get("mime", "").strip()
    if mime:
        rows = rows.filter(pk__in=Attachment.objects.filter(mime__unicode_icontains=mime).values("message_id"))
    levels = {"high": Q(incident_risk__gte=HIGH_RISK),
              "medium": Q(incident_risk__gte=MEDIUM_RISK, incident_risk__lt=HIGH_RISK),
              "low": Q(incident_risk__lt=MEDIUM_RISK)}
    if request.GET.get("severity") in levels:
        rows = rows.filter(levels[request.GET["severity"]])
    if status in {"PENDING", "PROCESSING", "ANALYZED", "PARTIAL", "FAILED", "REVIEW", "UNKNOWN", "EXCLUDED", "GROUP_REVIEW", "INCOMPLETE"}:
        from records.dlp_completeness import status_message_ids
        states = {"REVIEW"} if status == "GROUP_REVIEW" else {"PARTIAL", "FAILED", "UNKNOWN", "REVIEW"} if status == "INCOMPLETE" else {status}
        if getattr(request, "mice_list_projection", False):
            from records.workspace_summary import apply_status_filter
            rows = apply_status_filter(rows, states)
        else:
            rows = rows.filter(pk__in=status_message_ids(rows.order_by(), states))
    sort = {"date": "created_at", "sender": "sender", "subject": "subject",
            "risk": "incident_risk"}.get(request.GET.get("sort"), "created_at")
    if sort in {"sender", "subject"} and not request.user.has_perm("identity.view_originals"):
        sort = "created_at"
    column = F(sort)
    order = column.asc(nulls_last=True) if request.GET.get("order") == "asc" else column.desc(nulls_last=True)
    rows = rows.order_by(order, "pk")
    return rows, query, status


@require_GET
@list_workspace
def messages(request):
    error = access(request)
    if error is not None:
        return error
    rows, query, status = filtered_messages(request)
    params = request.GET.copy()
    params["view"] = "messages"
    messages_url = "?" + params.urlencode()
    params["view"] = "threads"
    threads_url = "?" + params.urlencode()
    if request.GET.get("view") == "threads":
        error = access(request, originals=True)
        if error is not None:
            return error
        from records.thread_presentation import thread_list
        return render(request, "records/messages.html", {
            **thread_list(request, rows), "thread_view": True, "query": query, "status": status,
            "date_sort": date_sort(request.GET), "risk_sort": column_sort(request.GET, "risk"), "subject_sort": column_sort(request.GET, "subject"), "sender_sort": column_sort(request.GET, "sender"), "messages_url": messages_url, "threads_url": threads_url,
            "sources": MailEvent.objects.values_list("source", flat=True).distinct().order_by("source"),
        })
    page_size = 100 if request.GET.get("page_size") == "100" else 50
    page = WorkspacePaginator(rows, page_size, request=request).get_page(request.GET.get("page"))
    identifiers = [row.pk for row in page]
    deliveries = {}
    for event in MailEvent.objects.filter(message_id__in=identifiers).only("message_id", "direction", "created_at").order_by("message_id", "created_at", "pk").distinct("message_id"):
        deliveries.setdefault(event.message_id, event)
    populate_status(page, use_summary=getattr(request, "mice_list_projection", False))
    for row in page:
        row.delivery = deliveries.get(row.pk)
    return render(request, list_template(request, "records/messages.html", "records/_message_results.html"), {
        "bulk_training_notice": "" if (getattr(request, "mice_prefetch", False) or getattr(request, "mice_list_live", False)) else getattr(request, "session", {}).pop("bulk_training_notice", ""),
        "page": page, "query": query, "status": status, "date_sort": date_sort(request.GET), "risk_sort": column_sort(request.GET, "risk"), "subject_sort": column_sort(request.GET, "subject"), "sender_sort": column_sort(request.GET, "sender"),
        "request_token": uuid4().hex,
        "messages_url": messages_url, "threads_url": threads_url,
        "pagination_query": pagination_query(request.GET),
        "sources": MailEvent.objects.values_list("source", flat=True).distinct().order_by("source"),
    })


@require_GET
def imports(request):
    error = access(request, write=True)
    if error is not None:
        return error
    from pipeline.rejections import SMTP_PREFIX
    rows = ImportRecord.objects.select_related("message").order_by("-created_at", "-pk")
    status = request.GET.get("status", "")
    source = request.GET.get("source", "")
    if status in {"SAVED", "REJECTED"}:
        rows = rows.filter(status=status)
    if source == "smtp":
        rows = rows.filter(source_key__startswith=SMTP_PREFIX) if status == "REJECTED" else rows.filter(
            Q(source_key__startswith="smtp:") | Q(source_key__startswith=SMTP_PREFIX))
    query = request.GET.copy()
    query.pop("page", None)
    return render(request, "records/imports.html", {"page": Paginator(rows, 50).get_page(request.GET.get("page")),
        "status_filter": status, "source_filter": source, "import_query": query.urlencode()})
