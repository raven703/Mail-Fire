"""Read-only communication navigation backed by bounded maintenance indexing."""
import hashlib
import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Count, Exists, Max, Min, OuterRef, Q
from django.db.models.functions import Lower
from django.utils import timezone

from records.models import Address, Attachment, CommunicationEdge, CommunicationProjection, Incident, Message, Setting

CURSOR = "communication_index_cursor"
BATCH_SIZE = 200
PERIODS = (7, 30, 90)


def canonical(value):
    if not isinstance(value, str):
        return ""
    value = value.strip().lower()
    if not value or len(value) > 320:
        return ""
    try:
        validate_email(value)
    except ValidationError:
        return ""
    return value


def contacts(values):
    return tuple(sorted({email for value in values if (email := canonical(value))}))


def pairs(sender, recipients):
    sender = canonical(sender)
    recipients = contacts(recipients if isinstance(recipients, list) else [])
    return [(sender, recipient) for recipient in recipients] if recipients else ([(sender, "")] if sender else [])


@transaction.atomic
def index_message(message):
    # Retention and concurrent repair must serialize on the same parent row.
    message = Message.objects.select_for_update().filter(pk=message.pk).first()
    if message is None:
        return False
    edges = pairs(message.sender, message.recipients)
    fingerprint = hashlib.sha256(json.dumps([edges, message.created_at.isoformat()]).encode()).hexdigest()
    item = CommunicationProjection.objects.filter(pk=message.pk).first()
    if item and item.fingerprint == fingerprint:
        return False
    item, _ = CommunicationProjection.objects.update_or_create(message=message, defaults={"fingerprint": fingerprint})
    item.edges.all().delete()
    CommunicationEdge.objects.bulk_create([
        CommunicationEdge(projection=item, sender=sender, recipient=recipient, observed_at=message.created_at)
        for sender, recipient in edges
    ], batch_size=500)
    return True


@transaction.atomic
def refresh_batch(limit=BATCH_SIZE):
    # Missing messages first; a rotating cursor repairs existing projections
    # after parse/reanalysis. No original blobs, no LDAP, no DLP callbacks.
    Setting.objects.get_or_create(pk=CURSOR, defaults={"value": {}})
    state = Setting.objects.select_for_update().get(pk=CURSOR)
    base = Message.objects.only("id", "sender", "recipients", "created_at")
    pending = list(base.filter(communication_projection__isnull=True).order_by("created_at", "pk")[:limit // 2])
    after = state.value.get("after", "")
    revisit = list(base.filter(pk__gt=after, communication_projection__isnull=False)
                   .order_by("pk")[:limit - len(pending)])
    changed = 0
    for message in pending + revisit:
        current = base.select_for_update(skip_locked=True).filter(pk=message.pk).first()
        if current:
            changed += index_message(current)
    state.value = {"after": revisit[-1].pk if len(revisit) == limit - len(pending) and revisit else "",
                   "updated_at": timezone.now().isoformat()}
    state.save(update_fields=["value"])
    return {"checked": len(pending) + len(revisit), "changed": changed}


def maintain(job):
    from pipeline.services import finish, locked_current

    with transaction.atomic():
        locked_current(job.pk, job.token)
        result = refresh_batch()
        finish(job.pk, job.token, result)


def edges_for(addresses, *, peer=()):
    rows = CommunicationEdge.objects.filter(Q(sender__in=addresses) | Q(recipient__in=addresses))
    if peer:
        rows = rows.filter(Q(sender__in=addresses, recipient__in=peer) |
                           Q(recipient__in=addresses, sender__in=peer))
    return rows


def message_ids(addresses, peer=(), side=""):
    rows = edges_for(addresses, peer=peer)
    if side == "in":
        rows = rows.filter(recipient__in=addresses)
    elif side == "out":
        rows = rows.filter(sender__in=addresses)
    return rows.values("projection_id")


def index_status():
    pending = Message.objects.filter(communication_projection__isnull=True)
    return {"pending": pending.count(), "oldest": pending.aggregate(oldest=Min("created_at"))["oldest"],
            "updated": Setting.objects.filter(pk=CURSOR).values_list("value", flat=True).first()}


def activity(addresses, days=30, now=None, start=None, end=None, index=None, limit=10):
    now = now or timezone.now()
    days = days if days in PERIODS else 30
    start, now = start or now - timedelta(days=days), end or now
    rows = edges_for(addresses)
    dates = rows.aggregate(first=Min("observed_at"), last=Max("observed_at"))
    current = rows.filter(observed_at__gte=start, observed_at__lt=now)
    ids = current.values("projection_id")
    counts = current.aggregate(
        incoming=Count("projection_id", filter=Q(recipient__in=addresses), distinct=True),
        outgoing=Count("projection_id", filter=Q(sender__in=addresses), distinct=True),
    )
    top, more = correspondents(addresses, start, now, limit) if limit else ([], False)
    return {**dates, **counts, "days": days, "top": top, "more": more,
            "incidents": Incident.objects.filter(message_id__in=ids).count(),
            "attachments": Attachment.objects.filter(message_id__in=ids).values("message_id").distinct().count(),
            "index_status": index if index is not None else index_status()}


def peer_addresses(identity_ids):
    # Match the SQL ownership rule even for case variants in legacy records.
    duplicate = Address.objects.alias(normalized=Lower("email")).filter(
        normalized=Lower(OuterRef("email"))).exclude(pk=OuterRef("pk"))
    return Address.objects.filter(identity_id__in=identity_ids).filter(~Exists(duplicate))


def correspondents(addresses, start, now, limit=10, offset=0):
    # Resolve one unambiguous owner per canonical email and rank the exact
    # peer groups in SQL. Distinct message IDs prevent alias/To+Cc inflation.
    with connection.cursor() as cursor:
        cursor.execute("""
            WITH peers AS (
                SELECT recipient AS email, projection_id, true AS outgoing
                FROM records_communicationedge
                WHERE sender = ANY(%s) AND recipient <> '' AND NOT recipient = ANY(%s)
                  AND observed_at >= %s AND observed_at < %s
                UNION ALL
                SELECT sender AS email, projection_id, false AS outgoing
                FROM records_communicationedge
                WHERE recipient = ANY(%s) AND sender <> '' AND NOT sender = ANY(%s)
                  AND observed_at >= %s AND observed_at < %s
            ), resolved AS MATERIALIZED (
                -- Bulk imports can leave PostgreSQL estimating only two edges.
                -- Resolve each distinct peer once, without joining its owner
                -- list back to every edge in a potentially quadratic loop.
                SELECT k.email, k.incoming_ids, k.outgoing_ids, owner.identity_id, owner.address_id
                FROM (SELECT email,
                        array_agg(projection_id) FILTER (WHERE NOT outgoing) AS incoming_ids,
                        array_agg(projection_id) FILTER (WHERE outgoing) AS outgoing_ids
                      FROM peers GROUP BY email) k
                LEFT JOIN LATERAL (
                    SELECT min(identity_id) AS identity_id, min(id) AS address_id
                    FROM addresses WHERE lower(email) = k.email
                    HAVING count(*) = 1
                ) owner ON true
            )
            SELECT min(p.email), p.identity_id, min(p.address_id), count(DISTINCT edge.id) AS n,
                   count(DISTINCT edge.id) FILTER (WHERE NOT edge.outgoing) AS incoming,
                   count(DISTINCT edge.id) FILTER (WHERE edge.outgoing) AS outgoing
            FROM resolved p CROSS JOIN LATERAL (
                SELECT unnest(p.incoming_ids) AS id, false AS outgoing
                UNION ALL
                SELECT unnest(p.outgoing_ids) AS id, true AS outgoing
            ) edge
            GROUP BY p.identity_id, CASE WHEN p.identity_id IS NULL THEN p.email ELSE '' END
            ORDER BY n DESC, min(p.email) LIMIT %s OFFSET %s
        """, [list(addresses), list(addresses), start, now,
              list(addresses), list(addresses), start, now, limit + 1, offset])
        ranked = cursor.fetchall()
    more = len(ranked) > limit
    ranked = ranked[:limit]
    known = Address.objects.select_related("identity").in_bulk([row[2] for row in ranked if row[2]])
    aliases_by_identity = {}
    for row in peer_addresses([r[1] for r in ranked if r[1]]).values("email", "identity_id"):
        aliases_by_identity.setdefault(row["identity_id"], []).append(row["email"])
    top = []
    for email, identity_id, address_id, count, incoming, outgoing in ranked:
        address = known.get(address_id)
        top.append({"email": email, "label": address.identity.name if address and identity_id else email,
                    "identity_id": identity_id, "address_id": address_id,
                    "kind": address.kind if address else "unknown", "count": count,
                    "incoming": incoming, "outgoing": outgoing,
                    "aliases": contacts(aliases_by_identity.get(identity_id, [email]))})
    for peer in top:
        peer["aliases"] = [email for email in peer["aliases"] if email not in addresses]
        peer["width"] = round(peer["count"] * 100 / max(1, top[0]["count"]))
    return top, more


def page_address_stats(addresses, days=30):
    """Two aggregate queries for the visible page, never N+1 per address."""
    result = {email: {"incoming": 0, "outgoing": 0, "last": None} for email in addresses}
    now = timezone.now()
    for field, key in (("sender", "outgoing"), ("recipient", "incoming")):
        rows = (CommunicationEdge.objects.filter(**{field + "__in": addresses})
                .values(field).annotate(last=Max("observed_at"),
                    n=Count("projection_id", distinct=True,
                            filter=Q(observed_at__gte=now - timedelta(days=days), observed_at__lt=now))))
        for row in rows:
            stats = result[row[field]]
            stats[key] = row["n"]
            if stats["last"] is None or row["last"] > stats["last"]:
                stats["last"] = row["last"]
    return result
