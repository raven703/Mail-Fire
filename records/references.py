"""Native reference catalog. Sample personal fields never become template data."""

import hashlib
from uuid import uuid4

import httpx
from django import forms
from django.conf import settings
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from app.document_templates import TEMPLATES, match_document, template_config
from app.fingerprints import fingerprint
from pipeline.parser_client import call
from pipeline.services import enqueue
from records.models import Audit, Blob, Reference, SemanticChunk
from records.operations import admin_access
from records.ui_filters import pagination_query
from records.workspace import access


class ReferenceForm(forms.Form):
    file = forms.FileField(label="Документ", required=False)
    force_ocr = forms.BooleanField(required=False, label="Принудительный OCR (для проверки образца PDF)")
    template_type = forms.ChoiceField(required=False, label="Тип эталона", choices=[
        ("", "Содержимое документа"), *[(key, value["label"]) for key, value in TEMPLATES.items()],
    ])

    def clean_file(self):
        value = self.cleaned_data["file"]
        if value is not None and not 0 < value.size <= settings.MICE_MAX_MESSAGE_BYTES:
            raise forms.ValidationError("Неверный размер документа")
        return value

    def clean(self):
        values = super().clean()
        if not values.get("template_type") and not values.get("file"):
            self.add_error("file", "Выберите документ.")
        return values


def prepare_reference(data, name, kind, extracted):
    if kind:
        spec = template_config(kind)
        if extracted is not None:
            if extracted.get("status") not in {"ANALYZED", "PARTIAL"} or not extracted.get("text"):
                raise ValueError("Текст не извлечён; состояние: " + str(extracted.get("status", "UNKNOWN")))
            if not match_document(extracted["text"], spec):
                raise ValueError("Образец не подтверждает тип документа")
        return {
            "name": TEMPLATES[kind]["label"] + " — шаблон",
            "data": ("document-template:" + kind).encode(),
            "text": " ".join(spec["anchors"]), "fingerprint": {"document_template": spec},
        }
    if not isinstance(extracted.get("text"), str) or not extracted["text"].strip() or extracted.get("status") not in {"ANALYZED", "PARTIAL"}:
        status = extracted.get("status", "UNKNOWN")
        raise ValueError("Текст не извлечён; состояние: " + str(status))
    text = extracted["text"]
    return {"name": name[:1024], "data": data, "text": text, "fingerprint": fingerprint(text)}


@transaction.atomic
def save_reference(actor, prepared):
    data = prepared["data"]
    digest = hashlib.sha256(data).hexdigest()
    Blob.objects.get_or_create(sha=digest, defaults={"data": data, "size": len(data)})
    if prepared["fingerprint"].get("document_template"):
        existing = Reference.objects.filter(fingerprint__document_template__kind=prepared["fingerprint"]["document_template"]["kind"]).first()
        if existing:
            return existing
    row = Reference.objects.create(
        name=prepared["name"], blob_sha_ref_id=digest, text=prepared["text"], fingerprint=prepared["fingerprint"],
    )
    Audit.objects.create(actor=actor.pk, action="reference_upload", target=row.pk,
                         details={"template": "document_template" in row.fingerprint})
    if settings.MICE_SEMANTIC_AUTO_INDEX and "document_template" not in row.fingerprint:
        enqueue("semantic.reindex", {"items": [["reference", row.pk]], "actor": actor.pk},
                "reference-upload:" + row.pk)
    return row


def indexed_references():
    from records.semantic import MODEL
    chunks = SemanticChunk.objects.filter(source_type="reference", source_id=OuterRef("pk"), model=MODEL).order_by()
    return Reference.objects.annotate(
        chunk_count=Subquery(chunks.values("source_id").annotate(count=Count("pk")).values("count")),
    )


def reference_matches(identifier):
    with connection.cursor() as cursor:
        cursor.execute("""SELECT i.id, m.subject, i.created_at, f->>'confidence', f->>'excerpt'
                       FROM incidents i JOIN messages m ON m.id=i.message_id
                       CROSS JOIN LATERAL jsonb_array_elements(i.findings) AS f
                       WHERE f->>'rule_id' IN (%s,%s) OR f->>'reference_id'=%s ORDER BY i.created_at DESC LIMIT 100""", [identifier, "document-template:"+identifier, identifier])
        return [dict(zip(("id", "subject", "at", "confidence", "excerpt"), row, strict=True))
                for row in cursor.fetchall()]


@transaction.atomic
def update_reference(actor, identifier, action):
    row = get_object_or_404(Reference.objects.select_for_update().defer("text"), pk=identifier)
    if action == "delete":
        SemanticChunk.objects.filter(source_type="reference", source_id=row.pk).delete()
        row.delete()
        Audit.objects.create(actor=actor.pk, action="reference_delete", target=identifier)
    else:
        if row.fingerprint.get("document_template"):
            raise ValueError("Для шаблонов документов семантический индекс не используется")
        job = enqueue("semantic.reindex", {"items": [["reference", row.pk]], "actor": actor.pk},
                      "reindex:" + uuid4().hex)
        Audit.objects.create(actor=actor.pk, action="reference_reindex", target=row.pk,
                             details={"job": str(job.pk)})


@require_http_methods(["GET", "POST"])
def references(request, reference_id=None):
    denied = access(request, originals=True)
    if denied is not None:
        return denied
    can_edit = request.user.has_perm("identity.investigate")
    admin = request.user.has_perm("identity.administer")
    tab = request.GET.get("tab", "fingerprint")
    if tab not in {"templates", "fingerprint", "semantic"}:
        return HttpResponseBadRequest("Неизвестная вкладка")
    form = None
    error = ""
    action = request.POST.get("action", "upload")
    if request.method == "POST":
        if reference_id and action in {"delete", "reindex"}:
            denied = admin_access(request) if action == "delete" else access(request, write=True)
            if denied is not None:
                return denied
            try:
                update_reference(request.user, reference_id, action)
            except ValueError as exc:
                error = str(exc)
            else:
                return redirect(reverse("references-page") + "?tab=" + tab)
        elif not reference_id and action == "upload":
            denied = access(request, write=True)
            if denied is not None:
                return denied
            form = ReferenceForm(request.POST, request.FILES)
            if form.is_valid():
                upload = form.cleaned_data["file"]
                try:
                    kind = form.cleaned_data["template_type"]
                    data = upload.read(settings.MICE_MAX_MESSAGE_BYTES + 1) if upload else b""
                    if upload and not 0 < len(data) <= settings.MICE_MAX_MESSAGE_BYTES:
                        raise ValueError("Неверный размер документа")
                    extracted = call("extract", data, upload.name, ocr=True, force_ocr=form.cleaned_data["force_ocr"]) if upload else None
                    prepared = prepare_reference(data, upload.name if upload else "", kind, extracted)
                except (ValueError, KeyError, TypeError, RuntimeError, httpx.HTTPError) as exc:
                    from pipeline.parser_errors import ParserError
                    reason = exc.reason if isinstance(exc, ParserError) else str(exc) if isinstance(exc, ValueError) and str(exc).startswith(("Текст не извлечён", "Образец не подтверждает", "Неверный размер")) else type(exc).__name__
                    form.add_error(None, "Документ не принят: " + reason)
                else:
                    save_reference(request.user, prepared)
                    return redirect(reverse("references-page") + "?tab=" + tab)
        else:
            return HttpResponseBadRequest("Неизвестное действие")
    elif can_edit and request.GET.get("new"):
        form = ReferenceForm(initial={"template_type": request.GET.get("kind", "")})
    context = {"tab": tab, "form": form, "template_types": TEMPLATES, "error": error, "can_edit": can_edit, "admin": admin}
    if reference_id:
        details = indexed_references().exclude(fingerprint__has_key="visual_template").select_related("blob_sha_ref").defer("blob_sha_ref__data")
        if request.GET.get("settings") or request.method == "POST":
            context["settings_row"] = get_object_or_404(details.defer("text"), pk=reference_id)
        else:
            row = get_object_or_404(details, pk=reference_id)
            Audit.objects.create(actor=request.user.pk, action="reference_view", target=row.pk)
            context.update(view_row=row, matches=reference_matches(row.pk))
    query = request.GET.get("q", "").strip()[:200]
    rows = indexed_references().exclude(fingerprint__has_key="visual_template").filter(name__unicode_icontains=query)
    rows = rows.filter(fingerprint__has_key="document_template") if tab == "templates" else rows.exclude(fingerprint__has_key="document_template")
    rows = rows.order_by("-created_at", "-pk")
    stats = rows.aggregate(total=Count("pk"), indexed=Count("pk", filter=Q(chunk_count__gt=0)),
                           bytes=Sum("blob_sha_ref__size", default=0))
    page = Paginator(rows.select_related("blob_sha_ref").defer("text", "blob_sha_ref__data"), 50).get_page(request.GET.get("page"))
    context.update(page=page, stats=stats, query=query, pagination_query=pagination_query(request.GET))
    return render(request, "records/references.html", context, status=400 if request.method == "POST" else 200)
