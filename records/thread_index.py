"""Bounded, retryable navigation index, executed only by maintenance workers.

No signals, analysis callbacks, original downloads or writes on page requests.
The rotating cursor also repairs metadata changed by a later extraction/reanalysis.
"""
import hashlib
import json
import logging
from datetime import timezone
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q

from records.mail_threads import ThreadMail, WINDOW, group_messages
from records.models import MailThread, MailThreadEntry, MailThreadToken, Message, Setting

logger = logging.getLogger(__name__)
CURSOR = "mail_thread_cursor"
BATCH_SIZE = 50
MAX_COMPONENT = 2000


def digest(value):
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def metadata(message):
    row = ThreadMail.from_message(message)
    values = {
        "subject": row.subject, "participants": sorted(row.participants),
        "own_ids": sorted(row.own_ids), "parent_ids": sorted(row.parent_ids),
        "sent_at": row.sent.replace(tzinfo=None) if row.sent else None, "reply": row.reply,
    }
    values["signature"] = digest(json.dumps([row.subject, sorted(row.participants)], ensure_ascii=True))
    values["fingerprint"] = digest(json.dumps(values, sort_keys=True, default=str))
    return values


def as_mail(entry):
    return ThreadMail(entry.pk, entry.subject, frozenset(entry.participants),
                      frozenset(entry.own_ids), frozenset(entry.parent_ids),
                      entry.sent_at.replace(tzinfo=timezone.utc) if entry.sent_at else None, entry.reply)


def regroup(entry):
    """Recompute only the connected neighborhood, including old threads on splits."""
    found = {entry.pk: entry}
    frontier = [entry]
    while frontier:
        threads = {row.thread_id for row in frontier}
        tokens = {digest(token) for row in frontier for token in row.own_ids + row.parent_ids}
        criteria = Q(thread_id__in=threads) | Q(tokens__digest__in=tokens)
        for row in frontier:
            if row.subject and len(row.participants) >= 2 and row.sent_at:
                criteria |= Q(signature=row.signature, sent_at__gte=row.sent_at - WINDOW,
                              sent_at__lte=row.sent_at + WINDOW)
        neighbors = list(MailThreadEntry.objects.filter(criteria).exclude(pk__in=found)
                         .distinct().order_by("pk")[:MAX_COMPONENT + 1])
        if len(found) + len(neighbors) > MAX_COMPONENT:
            # Roll back, never persist a partially regrouped component.
            raise ValueError("Conversation neighborhood exceeds safe indexing limit")
        found.update((row.pk, row) for row in neighbors)
        frontier = neighbors
    used = set()
    old_threads = {row.thread_id for row in found.values()}
    for keys, method in group_messages(as_mail(row) for row in found.values()):
        available = {found[key].thread_id for key in keys} - used
        thread = (MailThread.objects.filter(pk__in=available).order_by("created_at", "pk").first()
                  if available else MailThread.objects.create())
        used.add(thread.pk)
        if thread.method != method:
            thread.method = method
            thread.save(update_fields=["method"])
        MailThreadEntry.objects.filter(pk__in=keys).exclude(thread=thread).update(thread=thread)
    MailThread.objects.filter(pk__in=old_threads - used, entries__isnull=True).delete()


def index_message(message):
    """Caller holds the maintenance cursor lock and an atomic savepoint."""
    values = metadata(message)
    entry = MailThreadEntry.objects.filter(pk=message.pk).first()
    if entry and entry.fingerprint == values["fingerprint"]:
        # A deleted bridge can split a conversation even when surviving headers
        # have not changed. Revisit only this bounded neighborhood, never all mail.
        regroup(entry)
        return False
    if message.format == "eml":
        # Legacy extraction flattened duplicate headers. Recover top-level mail
        # headers only, never headers from an attached message/rfc822 part.
        raw = bytes(message.original_sha_ref.data)
        parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        headers = {name.casefold(): [str(value) for value in parsed.get_all(name)] for name in parsed.keys()}
        if headers:
            source_fingerprint = values["fingerprint"]
            values = metadata(SimpleNamespace(pk=message.pk, subject=message.subject,
                                             sender=message.sender, recipients=message.recipients,
                                             headers=headers))
            values["fingerprint"] = source_fingerprint
    if entry is None:
        entry = MailThreadEntry.objects.create(message=message, thread=MailThread.objects.create(), **values)
    else:
        for key, value in values.items():
            setattr(entry, key, value)
        entry.save()
    entry.tokens.all().delete()
    MailThreadToken.objects.bulk_create([
        MailThreadToken(entry=entry, digest=digest(token))
        for token in set(entry.own_ids + entry.parent_ids)
    ])
    regroup(entry)
    return True


def refresh_batch(limit=BATCH_SIZE):
    changed = failed = 0
    with transaction.atomic():
        Setting.objects.get_or_create(pk=CURSOR, defaults={"value": {}})
        cursor = Setting.objects.select_for_update().get(pk=CURSOR)
        after = cursor.value.get("after", "")
        messages = list(Message.objects.filter(pk__gt=after).order_by("pk")
                        .only("id", "headers", "subject", "sender", "recipients")[:limit])
        for message in messages:
            try:
                with transaction.atomic():
                    # The FK/row lock also serializes against deletion, not analysis.
                    message = Message.objects.select_for_update().get(pk=message.pk)
                    changed += index_message(message)
            except Message.DoesNotExist:
                continue
            except Exception:
                failed += 1
                logger.warning("Conversation indexing deferred for message %s", message.pk)
        cursor.value = {"after": messages[-1].pk if len(messages) == limit else ""}
        cursor.save(update_fields=["value"])
        MailThread.objects.filter(entries__isnull=True).delete()
    return {"checked": len(messages), "changed": changed, "failed": failed}


def maintain(job):
    from pipeline.services import finish, locked_current

    result = refresh_batch()
    with transaction.atomic():
        locked_current(job.pk, job.token)
        finish(job.pk, job.token, result)