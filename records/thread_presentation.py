"""Permission-gated, paginated presentation of persisted conversations."""
from django.core.paginator import Paginator
from django.db.models import Count, Max, Min, OuterRef, Subquery

from records.models import Attachment, Incident, MailEvent, MailThreadEntry


def conversation_context(request, message):
    if not request.user.has_perm("identity.view_originals"):
        return {}
    entry = MailThreadEntry.objects.filter(message=message).first()
    rows = (MailThreadEntry.objects.filter(thread_id=entry.thread_id).select_related("message")
            if entry else MailThreadEntry.objects.none())
    rows = rows.order_by("sent_at", "message__created_at", "pk")
    page = Paginator(rows, 50).get_page(request.GET.get("conversation_page"))
    ids = [row.pk for row in page]
    attachments, incidents, events = {}, {}, {}
    for row in Attachment.objects.filter(message_id__in=ids).only("id", "message_id", "name").order_by("created_at", "pk"):
        attachments.setdefault(row.message_id, []).append(row)
    for row in Incident.objects.filter(message_id__in=ids).only("id", "number", "message_id", "risk", "findings").order_by("-risk", "pk"):
        incidents.setdefault(row.message_id, []).append(row)
    for row in MailEvent.objects.filter(message_id__in=ids).only("id", "message_id", "direction").order_by("created_at", "pk"):
        events.setdefault(row.message_id, row)
    for row in page:
        row.attachments = attachments.get(row.pk, [])
        row.incidents = incidents.get(row.pk, [])
        row.delivery = events.get(row.pk)
    params = request.GET.copy()
    params.pop("conversation_page", None)
    params["tab"] = "conversation"
    return {"conversation_page": page, "conversation_count": page.paginator.count or 1,
            "conversation_indexed": entry is not None, "conversation_query": params.urlencode(),
            "initial_tab": "message-conversation" if request.GET.get("tab") == "conversation" else ""}


def thread_list(request, filtered_messages):
    """Filters select conversations; totals cover their entire persisted membership."""
    from records.models import MailThread

    entries = MailThreadEntry.objects.filter(message_id__in=filtered_messages.values("pk"))
    risks = MailThreadEntry.objects.filter(thread_id=OuterRef("pk"), message_id__in=Incident.objects.values("message_id")).annotate(
        current_risk=Subquery(Incident.objects.filter(message_id=OuterRef("message_id")).values("risk")[:1])
    ).order_by("-current_risk").values("current_risk")
    rows = MailThread.objects.filter(pk__in=entries.values("thread_id")).annotate(
        total=Count("entries", distinct=True), last_received=Max("entries__message__created_at"),
        first_received=Min("entries__message__created_at"),
        risk=Subquery(risks[:1]),
        first_subject=Min("entries__message__subject"), first_sender=Min("entries__message__sender"),
        representative_id=Subquery(MailThreadEntry.objects.filter(thread_id=OuterRef("pk"))
                                  .order_by("-message__created_at", "pk").values("message_id")[:1]),
    )
    sort = {"date": "last_received", "risk": "risk", "sender": "first_sender",
            "subject": "first_subject"}.get(request.GET.get("sort"), "last_received")
    from django.db.models import F
    column = F(sort)
    order = column.asc(nulls_last=True) if request.GET.get("order") == "asc" else column.desc(nulls_last=True)
    page = Paginator(rows.order_by(order, "pk"), 50).get_page(request.GET.get("thread_page"))
    from records.models import Message
    representatives = Message.objects.in_bulk([row.representative_id for row in page])
    for row in page:
        row.message = representatives.get(row.representative_id)
    params = request.GET.copy()
    params.pop("thread_page", None)
    return {"thread_page": page, "thread_pagination_query": params.urlencode()}