"""Human-reviewed, category-specific span annotations. No external API calls."""
import json
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from django.core import signing
from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache

from app.semantic_text import VERSION, prepare
from app.span_review import digest, validate_review
from records.models import Audit, Category, Setting, TrainingExample

SALT = "mice.spans.v1"
EMPTY = {"span_annotation_status": "unannotated", "threat_spans": []}


def prefix(pk):
    return "training-spans:" + digest(str(pk)) + ":"


def key(pk, category):
    return prefix(pk) + digest(category)


@receiver(post_delete, sender=TrainingExample)
def clear_reviews(sender, instance, using, **kwargs):
    Setting.objects.using(using).filter(key__startswith=prefix(instance.pk)).delete()


def state(row, category, stored):
    text = str(prepare(row.text))
    version = digest([VERSION, str(row.pk), text, row.text, sorted(row.labels), category])
    review = stored.get("review", EMPTY) if stored.get("version") == version else EMPTY
    return {"id": str(row.pk), "category": category, "positive": category in row.labels,
            "text": text, "revision": digest([version, review]), **review}, version


def batch(rows, category):
    values = dict(Setting.objects.filter(pk__in=[key(r.pk, category) for r in rows]).values_list("pk", "value"))
    return [state(r, category, values.get(key(r.pk, category), {}))[0] for r in rows]


def annotated_rows(queryset, category):
    rows = queryset if isinstance(queryset, list) else list(queryset.order_by("pk")[:10001])
    return [{"text": data["text"], "labels": r.labels, **validate_review(
        data["text"], data["positive"], data["span_annotation_status"], data["threat_spans"])}
        for r, data in zip(rows, batch(rows, category))]


def check(items, *, save=False, actor=None):
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("Выберите от 1 до 100 примеров.")
    if not all(isinstance(d, dict) and isinstance(d.get("id"), str)
               and isinstance(d.get("category"), str) for d in items):
        raise ValueError("Ожидаются строки JSONL с id и category.")
    ids = {d["id"] for d in items}
    category = items[0]["category"]
    if any(not value or len(value) > 36 or "\x00" in value for value in ids) or len(category) > 64 or "\x00" in category:
        raise ValueError("Недопустимый идентификатор.")
    if len(ids) != len(items) or any(d["category"] != category for d in items):
        raise ValueError("Повтор ID или разные категории.")
    if not Category.objects.filter(pk=category, active=True).exclude(mode="label").exists():
        raise ValueError("Категория недоступна.")
    query = TrainingExample.objects.filter(pk__in=ids).order_by("pk")
    if save:
        query = query.select_for_update()
    rows = {str(r.pk): r for r in query}
    if set(rows) != ids:
        raise ValueError("Пример не найден.")
    preview = []
    for item in items:
        row = rows[item["id"]]
        name = key(row.pk, category)
        stored = Setting.objects.filter(pk=name).values_list("value", flat=True).first() or {}
        current, version = state(row, category, stored)
        if set(item) - set(current):
            raise ValueError("JSONL содержит неизвестные поля.")
        if (item.get("text", current["text"]) != current["text"]
                or item.get("positive", current["positive"]) is not current["positive"]
                or item.get("revision") != current["revision"]):
            raise ValueError("Текст, метка или разметка изменились. Обновите данные.")
        review = validate_review(current["text"], current["positive"], item.get("span_annotation_status"),
                                 item.get("threat_spans"))
        if save:
            if review != {k: current[k] for k in EMPTY}:
                TrainingExample.objects.filter(pk=row.pk).update(training_revision=uuid4())
            if review == EMPTY:
                Setting.objects.filter(pk=name).delete()
            else:
                Setting.objects.update_or_create(pk=name, defaults={"value": {"version": version, "review": review}})
            Audit.objects.create(actor=actor.pk, action="training_spans", target=row.pk,
                                 details={"category": category, "status": review["span_annotation_status"],
                                          "count": len(review["threat_spans"])})
        preview.append({"original": current["text"], "id": row.pk, "category": category, "revision": current["revision"], **review,
                        "quotes": [current["text"][s["start"]:s["end"]] for s in review["threat_spans"]]})
    return preview


def marked_parts(text, spans):
    parts, start = [], 0
    for span in sorted(spans, key=lambda x: x["start"]):
        parts.extend([{"text": text[start:span["start"]], "marked": False},
                      {"text": text[span["start"]:span["end"]], "marked": True}])
        start = span["end"]
    parts.append({"text": text[start:], "marked": False})
    return parts


def review_fragments(row):
    stored = dict(Setting.objects.filter(pk__startswith=prefix(row.pk)).values_list("pk", "value"))
    result = []
    for category in Category.objects.filter(active=True).exclude(mode="label").only("pk", "name").order_by("name"):
        value = stored.get(key(row.pk, category.pk))
        if not value:
            continue
        data, _ = state(row, category.pk, value)
        if data["span_annotation_status"] != "unannotated":
            result.append({"category": category, "quotes": [data["text"][s["start"]:s["end"]] for s in data["threat_spans"]]})
    return result


@never_cache
def handle(request, back):
    action = request.POST.get("action")
    if action in ("span_export", "span_preview", "span_import") and not request.user.has_perm("identity.administer"):
        return HttpResponseForbidden("Требуются права администратора.")
    context = {"back": back, "tab": "examples", "admin": request.user.has_perm("identity.administer"),
               "can_label": True}
    try:
        if action in ("span_save", "span_import"):
            if action == "span_save":
                items = [json.loads(request.POST.get("annotation", ""))]
            else:
                actor, items = signing.loads(request.POST.get("ticket", ""), salt=SALT, max_age=900)
                if actor != request.user.pk:
                    return HttpResponseForbidden()
            with transaction.atomic():
                check(items, save=True, actor=request.user)
            return redirect(back)
        if action == "span_preview":
            upload = request.FILES.get("file")
            if not upload or upload.size > 5000000:
                raise ValueError("Выберите JSONL до 5 МБ.")
            lines = upload.read().decode("utf-8-sig").split("\n")
            items = [json.loads(line) for line in lines if line.strip()]
            preview = check(items)
            compact = [{k: v for k, v in d.items() if k not in ("quotes", "original")} for d in preview]
            context.update(preview=preview, ticket=signing.dumps([request.user.pk, compact], salt=SALT, compress=True))
        else:
            categories = Category.objects.filter(active=True).exclude(mode="label").order_by("name")
            if action == "span_export":
                category = get_object_or_404(categories, pk=request.POST.get("span_category")).pk
                ids = request.POST.getlist("example_ids")
                if not 1 <= len(ids) <= 100:
                    raise ValueError("Выберите от 1 до 100 примеров.")
                rows = list(TrainingExample.objects.filter(pk__in=ids))
                if len(rows) != len(ids):
                    raise ValueError("Обновите список примеров.")
                response = HttpResponse(content_type="application/x-ndjson")
                response["Content-Disposition"] = 'attachment; filename="mice-spans.jsonl"'
                for item in batch(rows, category):
                    response.write(json.dumps(item, ensure_ascii=False) + "\n")
                Audit.objects.create(actor=request.user.pk, action="training_spans_export", target=category,
                                     details={"ids": ids})
                return response
            row = get_object_or_404(TrainingExample, pk=request.GET.get("spans"))
            category = request.GET.get("span_category") or categories.filter(pk__in=row.labels).values_list("pk", flat=True).first()
            readonly = request.GET.get("view_spans") == "1"
            if not request.GET.get("span_category"):
                reviewed = review_fragments(row)
                if reviewed:
                    category = reviewed[0]["category"].pk
            context.update(sample=row, categories=categories, chosen=category, readonly=readonly,
                           return_filters=parse_qsl(urlsplit(back).query))
            if category:
                annotation = batch([row], get_object_or_404(categories, pk=category).pk)[0]
                context.update(annotation=annotation, marked_parts=marked_parts(annotation["text"], annotation["threat_spans"]))
    except (signing.BadSignature, ValueError, RecursionError) as exc:
        context["error"] = str(exc) if type(exc) is ValueError else "Проверьте JSONL или повторите предпросмотр."
    return render(request, "records/span_review.html", context)
