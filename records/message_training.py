"""Explicit, permission-checked labeling of messages without requiring incidents."""
import hashlib

from django.db import connection, transaction

from records.models import Audit, Category, Message, TrainingExample


@transaction.atomic
def save_message_example(actor, message_id, labels, approved=False):
    if not actor.has_perm("identity.investigate") or not actor.has_perm("identity.view_originals"):
        raise PermissionError("Нет доступа к содержимому письма")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('ml-message-label'))")
    message = Message.objects.select_for_update(of=("self",)).select_related("content").get(pk=message_id)
    if not message.content or len(message.content.text.strip()) < 10:
        raise ValueError("Содержимое письма ещё не извлечено")
    labels = sorted(set(labels))
    if not 1 <= len(labels) <= 20 or ("NORMAL" in labels and len(labels) != 1):
        raise ValueError("Выберите от 1 до 20 категорий; безопасный материал нельзя совмещать с категориями")
    if Category.objects.filter(active=True, pk__in=labels).count() != len(labels):
        raise ValueError("Выберите действующие категории")
    text = message.content.text
    if len(text) > 100000:
        raise ValueError("Текст превышает лимит 100000 символов; добавьте выбранный фрагмент вручную")
    digest = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()
    if TrainingExample.objects.filter(group_sha=digest).exists():
        raise ValueError("Такой текст уже есть в обучающих примерах; проверьте его разметку")
    example = TrainingExample.objects.create(
        text=text, labels=labels, approved=approved, group_sha=digest, source="message", source_message=message,
        reviewed_by_ref_id=actor.pk if approved else None,
    )
    Audit.objects.create(actor=actor.pk, action="ml_label_from_message", target=message.pk,
                         details={"example_id": example.pk, "categories": labels, "approved": approved})
    return example