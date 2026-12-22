"""Bulk labeling and dataset assembly from explicitly selected mail/examples.

Uses the same category picker, text, permissions and training form as single-item
labeling. No implicit training or publication; no modification of source mail.
"""
import hashlib
from uuid import uuid4

from django import forms
from django.core import signing
from django.db import connection, transaction
from django.db.models import Max
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from records.category_picker import LabelForm
from records.models import Audit, Category, MLDataset, Message, TrainingExample
from records.workspace import access

MAX_SELECTION = 1000
SALT = "mice.bulk-training.v1"


class BulkTrainingForm(LabelForm):
    label_mode = forms.ChoiceField(label="Разметка", choices=[
        ("keep", "Сохранить текущие категории"), ("replace", "Назначить выбранные категории всем примерам")])
    approval = forms.ChoiceField(label="Подтверждение разметки", choices=[
        ("keep", "Не менять подтверждение (изменённые метки требуют проверки)"),
        ("approve", "Подтвердить разметку всех примеров"),
        ("unapprove", "Снять подтверждение / исключить из обучения")])
    destination = forms.ChoiceField(label="Набор данных", choices=[
        ("keep", "Не менять набор / оставить отдельными примерами"),
        ("new", "Создать новый набор из выбранных примеров"),
        ("existing", "Добавить в существующий набор")])
    name = forms.CharField(label="Название нового набора", max_length=160, min_length=2, required=False)
    purpose = forms.ChoiceField(label="Назначение нового набора", choices=MLDataset.PURPOSES,
                                required=False, initial="training")
    target_dataset = forms.ModelChoiceField(label="Существующий набор",
        queryset=MLDataset.objects.none(), required=False)

    def __init__(self, *args, source, **kwargs):
        self.source = source
        super().__init__(*args, **kwargs)
        self.fields.pop("approved")
        self.fields["labels"].required = False
        self.fields["target_dataset"].queryset = MLDataset.objects.order_by("name", "-version", "pk")
        self.fields["target_dataset"].label_from_instance = lambda row: (
            f"{row.name} · v{row.version} · {row.get_purpose_display()}")
        if source == "messages":
            self.fields["label_mode"].choices = [("replace", "Назначить категории выбранным письмам")]
            self.fields["approval"].choices = [
                ("approve", "Подтвердить разметку"), ("unapprove", "Оставить на проверку")]

    def clean_labels(self):
        labels = sorted(set(self.cleaned_data["labels"]))
        if len(labels) > 20 or ("NORMAL" in labels and len(labels) != 1):
            raise forms.ValidationError("Безопасный материал нельзя совмещать с другими категориями; до 20 меток.")
        return labels

    def clean(self):
        values = super().clean()
        if values.get("label_mode") == "replace" and not values.get("labels"):
            self.add_error("labels", "Выберите категории для всех выбранных примеров.")
        if values.get("destination") == "new" and not values.get("name"):
            self.add_error("name", "Введите название нового набора.")
        if values.get("destination") == "existing" and not values.get("target_dataset"):
            self.add_error("target_dataset", "Выберите набор.")
        return values


def validate_labels(labels, valid):
    if (not isinstance(labels, list) or not 1 <= len(labels) <= 20
            or any(not isinstance(label, str) or label not in valid for label in labels)
            or ("NORMAL" in labels and len(labels) != 1)):
        raise ValueError("Выберите действующие категории. Безопасный материал нельзя совмещать с другими метками.")


def identifiers(values):
    result = list(dict.fromkeys(values))
    if not 1 <= len(result) <= MAX_SELECTION or any(not isinstance(key, str) or not key or len(key) > 36 for key in result):
        raise ValueError(f"Выберите от 1 до {MAX_SELECTION} записей. Для большой выборки уточните фильтр.")
    return result


def selection_query(request, source):
    if source == "messages":
        from records.messages import filtered_messages
        return filtered_messages(request)[0]
    if source == "examples":
        from records.model_management import example_filters, filtered_examples
        return filtered_examples(example_filters(request))
    if source == "dataset":
        dataset = get_object_or_404(MLDataset, pk=request.GET.get("dataset"))
        rows = TrainingExample.objects.filter(dataset=dataset)
        approval = request.GET.get("approval", "")
        return rows.filter(approved=approval == "approved") if approval in {"approved", "pending"} else rows
    raise ValueError("Неизвестный источник")


def scoped_rows(source, dataset_id=None):
    if source == "messages":
        return Message.objects.all()
    if source == "examples":
        return TrainingExample.objects.all()
    if source == "dataset" and dataset_id:
        return TrainingExample.objects.filter(dataset_id=dataset_id)
    raise ValueError("Неизвестный источник")


def return_location(request, source):
    if source == "messages":
        query = request.GET.copy()
        query["view"] = "messages"
        return reverse("messages-page") + "?" + query.urlencode()
    if source == "examples":
        from records.model_management import examples_url
        return examples_url(request)
    location = reverse("dataset-detail", args=[request.GET["dataset"]])
    from urllib.parse import urlencode
    params = {k: request.GET[k] for k in ("page", "approval") if request.GET.get(k)}
    if params:
        location += "?" + urlencode(params)
    return location


def refresh_datasets(ids):
    for dataset in MLDataset.objects.filter(pk__in=ids).order_by("pk"):
        rows = TrainingExample.objects.filter(dataset=dataset)
        dataset.example_count = rows.count()
        dataset.status = "REVIEW" if not dataset.example_count or rows.filter(approved=False).exists() else "READY"
        dataset.save(update_fields=["example_count", "status"])


@transaction.atomic
def apply_selection(actor, source, ids, values, *, dataset_id=None, go_training=False, operation_id=None):
    if not (actor.has_perm("identity.investigate") and actor.has_perm("identity.view_originals")):
        raise PermissionError("Требуется доступ к содержимому и разметке.")
    if go_training and not actor.has_perm("identity.administer"):
        raise PermissionError("Недостаточно прав для обучения.")
    ids = identifiers(ids)
    # Serialize dataset membership/counters and new dataset version allocation.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('ml-dataset-import'))")
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('ml-message-label'))")
    if operation_id and Audit.objects.filter(pk=operation_id).exists():
        raise ValueError("Эта операция уже выполнена. Вернитесь к списку.")
    valid = set(Category.objects.filter(active=True).values_list("pk", flat=True))
    labels = values.get("labels", [])
    replace = values["label_mode"] == "replace"
    if source == "messages" and not replace:
        raise ValueError("Для писем необходимо назначить категории.")
    if replace:
        validate_labels(labels, valid)
    destination = values["destination"]
    target = values.get("target_dataset") if destination == "existing" else None
    if destination == "existing" and target is None:
        raise ValueError("Выберите набор.")
    if destination == "new":
        purpose = values.get("purpose") or "training"
        if purpose not in dict(MLDataset.PURPOSES):
            raise ValueError("Неизвестное назначение набора.")
        name = values["name"]
        version = (MLDataset.objects.filter(name=name).aggregate(v=Max("version"))["v"] or 0) + 1
        target = MLDataset.objects.create(name=name, purpose=purpose, source="bulk-selection",
                                          version=version, status="DRAFT")
    if go_training and (target is None or target.purpose != "training"):
        raise ValueError("Для перехода к обучению создайте или выберите набор с назначением «Обучение».")
    rows = scoped_rows(source, dataset_id).filter(pk__in=ids)
    if rows.count() != len(ids):
        raise ValueError("Часть выбранных записей недоступна. Повторите выбор.")
    affected = set()
    if target:
        affected.add(target.pk)
    if source != "messages":
        affected.update(rows.exclude(dataset__isnull=True).values_list("dataset_id", flat=True))
    list(MLDataset.objects.select_for_update().filter(pk__in=affected).order_by("pk").values_list("pk", flat=True))
    stats = {"selected": len(ids), "created": 0, "updated": 0, "duplicates": 0,
             "unavailable": 0, "oversized": 0}
    approval = values["approval"]
    if source == "messages":
        seen = set()
        records = rows.select_for_update(of=("self",)).select_related("content").only("pk", "content__text").order_by("pk")
        batch, audits = [], []
        for message in records.iterator(chunk_size=16):
            text = message.content.text if message.content else ""
            if len(text.strip()) < 10:
                stats["unavailable"] += 1
                continue
            if len(text) > 100000:
                stats["oversized"] += 1
                continue
            digest = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()
            if digest in seen or TrainingExample.objects.filter(group_sha=digest).exists():
                stats["duplicates"] += 1
                continue
            seen.add(digest)
            approved = approval == "approve"
            sample = TrainingExample(text=text, labels=labels, group_sha=digest, source="message", source_message=message,
                dataset=target, approved=approved, reviewed_by_ref_id=actor.pk if approved else None)
            batch.append(sample)
            audits.append(Audit(actor=actor.pk, action="ml_label_from_message", target=message.pk,
                details={"example_id": sample.pk, "categories": labels, "approved": approved, "bulk": True,
                         "dataset": target.pk if target else None}))
            stats["created"] += 1
            if len(batch) >= 16:
                TrainingExample.objects.bulk_create(batch)
                Audit.objects.bulk_create(audits)
                batch, audits = [], []
        TrainingExample.objects.bulk_create(batch)
        Audit.objects.bulk_create(audits)
    else:
        samples = list(rows.select_for_update().defer("text").order_by("pk"))
        if len(samples) != len(ids):
            raise ValueError("Выбор изменился; повторите операцию.")
        # Do not silently duplicate a group already present in the destination.
        present = set(TrainingExample.objects.filter(dataset=target, group_sha__in=[r.group_sha for r in samples])
                      .exclude(pk__in=ids).values_list("group_sha", flat=True)) if target else set()
        changed, audits = [], []
        for row in samples:
            if target and row.dataset_id != target.pk and row.group_sha in present:
                stats["duplicates"] += 1
                continue
            before = {"labels": row.labels, "approved": row.approved, "dataset": row.dataset_id}
            if replace:
                row.labels = labels
                if before["labels"] != labels and approval == "keep":
                    row.approved = False
                    row.reviewed_by_ref_id = None
            if approval == "approve" and (replace or not row.approved):
                validate_labels(row.labels, valid)
                row.approved, row.reviewed_by_ref_id = True, actor.pk
            elif approval == "unapprove":
                row.approved, row.reviewed_by_ref_id = False, None
            if target:
                row.dataset_id = target.pk
                present.add(row.group_sha)
            after = {"labels": row.labels, "approved": row.approved, "dataset": row.dataset_id}
            if before != after:
                changed.append(row)
                audits.append(Audit(actor=actor.pk, action="ml_example_bulk", target=row.pk,
                                    details={"before": before, **after}))
            stats["updated"] += 1
        TrainingExample.objects.bulk_update(changed, ["labels", "approved", "reviewed_by_ref", "dataset"], batch_size=100)
        Audit.objects.bulk_create(audits, batch_size=100)
    if not stats["created"] and not stats["updated"]:
        # No empty dataset or partial membership operation.
        raise ValueError(f"Ничего не добавлено: дубликатов {stats['duplicates']}, без текста {stats['unavailable']}, слишком длинных {stats['oversized']}.")
    refresh_datasets(affected)
    Audit.objects.create(pk=operation_id or str(uuid4()), actor=actor.pk, action="ml_bulk_selection", target=target.pk if target else source,
                         details={**stats, "source": source, "destination": destination})
    return target, stats


@never_cache
@require_POST
def bulk_training(request, source):
    for permission in ({"write": True}, {"originals": True}):
        denied = access(request, **permission)
        if denied is not None:
            return denied
    if source not in {"messages", "examples", "dataset"}:
        return HttpResponseBadRequest("Неизвестный источник")
    action = request.POST.get("action", "")
    token = request.POST.get("selection", "")
    form = None
    error = ""
    if token:
        try:
            snapshot = signing.loads(token, salt=SALT, max_age=1800)
            if snapshot["actor"] != str(request.user.pk) or snapshot["source"] != source:
                raise ValueError("Выбор принадлежит другому пользователю.")
            ids = identifiers(snapshot["ids"])
            close = snapshot["return"]
            dataset_id = snapshot.get("dataset_id")
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            return HttpResponseBadRequest("Выбор устарел или недоступен. Вернитесь к списку и повторите выбор.")
        if action not in {"apply", "train", "finetune"}:
            return HttpResponseBadRequest("Неизвестное действие")
        form = BulkTrainingForm(request.POST, source=source)
        if form.is_valid():
            try:
                target, stats = apply_selection(request.user, source, ids, form.cleaned_data,
                    dataset_id=dataset_id, go_training=action in {"train", "finetune"}, operation_id=snapshot["operation_id"])
            except PermissionError:
                return HttpResponseForbidden("Недостаточно прав")
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                request.session["bulk_training_notice"] = f"Выбрано {stats['selected']}; создано {stats['created']}; обработано существующих {stats['updated']}; дубликатов {stats['duplicates']}; без текста {stats['unavailable']}; слишком длинных {stats['oversized']}."
                if action in {"train", "finetune"}:
                    return redirect(reverse("models-page") + "?tab=training&new=1&mode=" +
                                    ("finetune" if action == "finetune" else "new") + "&dataset=" + target.pk)
                return redirect("dataset-detail", target.pk) if target else redirect(close)
    else:
        dataset_id = request.GET.get("dataset") if source == "dataset" else None
        try:
            if request.POST.get("scope") == "filtered":
                ids = identifiers(list(selection_query(request, source).order_by("pk")
                                       .values_list("pk", flat=True)[:MAX_SELECTION+1]))
            else:
                ids = identifiers(request.POST.getlist("message_ids" if source == "messages" else "example_ids"))
            if scoped_rows(source, dataset_id).filter(pk__in=ids).count() != len(ids):
                raise ValueError("Часть выбранных записей недоступна.")
            close = return_location(request, source)
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))
        snapshot = {"source": source, "actor": str(request.user.pk), "ids": ids,
                    "dataset_id": dataset_id, "return": close, "operation_id": str(uuid4())}
        token = signing.dumps(snapshot, salt=SALT, compress=True)
        form = BulkTrainingForm(source=source, initial={"label_mode": "replace" if source == "messages" else "keep",
            "approval": "unapprove" if source == "messages" else "keep", "destination": "keep", "purpose": "training"})
    return render(request, "records/bulk_training.html", {
        "form": form, "selection": token, "selected_count": len(ids), "source": source,
        "close_url": close, "can_train": request.user.has_perm("identity.administer"), "error": error,
    }, status=400 if form.is_bound else 200)
