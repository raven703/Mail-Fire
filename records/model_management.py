"""Native model lifecycle; publication does not enable detection inference."""

import hashlib
import re
from uuid import uuid4

from django import forms
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models.functions import Left
from django.db.models import Case, CharField, Count, Exists, OuterRef, Q, Value, When
from django.urls import reverse
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from app.category_catalog import LEGACY_ALIASES
from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.category_picker import LabelForm
from records.datasets import update_dataset
from records.ml_status import ml_status
from records.models import Audit, Category, MLDataset, MLModel, TrainingExample, TrainingExampleUse
from records.operations import admin_access
from records.workspace import access


def snapshot_hash(rows):
    if rows and "threat_spans" in rows[0]:
        from app.span_review import digest
        return digest(rows)
    value = "\n".join(sorted(
        hashlib.sha256(re.sub(r"\s+", " ", row["text"]).strip().lower().encode()).hexdigest()
        + ":" + ",".join(sorted(row["labels"])) for row in rows
    ))
    return hashlib.sha256(value.encode()).hexdigest()


class TrainingLabelForm(forms.Form):
    name = forms.CharField(max_length=160, min_length=2, label="Название метки")
    description = forms.CharField(max_length=2000, required=False, label="Описание",
                                  widget=forms.Textarea(attrs={"rows": 2}))

    def clean_name(self):
        name = self.cleaned_data["name"]
        if Category.objects.filter(name__iexact=name).exists():
            raise forms.ValidationError("Название уже используется в каталоге категорий или меток")
        return name


class ParentModelSelect(forms.Select):
    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        if hasattr(value, "instance"):
            option["attrs"]["data-engine"] = value.instance.engine
        return option


class TrainingForm(forms.Form):
    mode = forms.ChoiceField(choices=[("new", "Обучить новую модель"), ("finetune", "Дообучить существующую")],
                             initial="new", widget=forms.HiddenInput, required=False)
    parent_model = forms.ModelChoiceField(queryset=MLModel.objects.none(), required=False,
                                         widget=ParentModelSelect, label="Исходная модель", empty_label="Выберите модель")
    name = forms.CharField(max_length=100, label="Название версии")
    dataset = forms.ModelChoiceField(queryset=MLDataset.objects.none(), required=False, label="Датасет",
                                     empty_label="Все допущенные к обучению примеры")
    include_added = forms.BooleanField(required=False, initial=True,
        label="Включить допущенные к обучению примеры вне датасетов (из писем, инцидентов и ручной разметки)")
    head_mode = forms.ChoiceField(required=False, initial="auto", label="Обучение Multi RuBERT", choices=[
        ("auto", "Автоматически"), ("classification", "Только классификация"), ("both", "Обе головы")])
    engine = forms.ChoiceField(required=False, label="Движок обучения", choices=[
        ("tfidf", "TF-IDF — лёгкий классификатор"), ("setfit", "SetFit"), ("rubert", "RuBERT-tiny2"), ("rubert-multitask", "Multi RuBERT · 2-head"),
    ])
    category = forms.ModelChoiceField(queryset=Category.objects.none(), required=False, label="Категория для модели",
                                      empty_label="Выберите категорию")
    min_f1 = forms.FloatField(min_value=0.5, max_value=1, initial=0.7, label="Минимальный F1",
                              widget=forms.NumberInput(attrs={"step": "0.01"}))

    def __init__(self, *args, preview=False, **kwargs):
        super().__init__(*args, **kwargs)
        if preview:
            self.fields["name"].required = False
            self.fields["min_f1"].required = False
        self.fields["dataset"].queryset = MLDataset.objects.filter(purpose="training").order_by("name", "-version")
        self.fields["dataset"].label_from_instance = lambda row: f"{row.name} (v{row.version})"
        self.fields["category"].queryset = Category.objects.filter(active=True).exclude(mode="label").exclude(pk__in=LEGACY_ALIASES).order_by("name")
        self.fields["category"].label_from_instance = lambda row: row.name
        self.fields["parent_model"].queryset = MLModel.objects.filter(engine__in=["tfidf", "rubert", "setfit", "rubert-multitask"]).defer("artifact").order_by("-created_at")
        self.fields["parent_model"].label_from_instance = lambda row: (
            f"{row.name} · {row.engine} · {row.created_at:%d.%m.%Y %H:%M}"
            + (" · опубликована" if row.active else " · неактивна"))

    def clean(self):
        values = super().clean()
        if values.get("mode") == "finetune":
            parent = values.get("parent_model")
            if not parent:
                self.add_error("parent_model", "Выберите исходную модель")
            else:
                values["engine"], values["category"] = parent.engine, parent.category
                if parent.category_id and not self.fields["category"].queryset.filter(pk=parent.category_id).exists():
                    self.add_error("parent_model", "Категория исходной модели недоступна для обучения")
        else:
            values["mode"] = "new"
            values["parent_model"] = None
            if not values.get("engine"):
                self.add_error("engine", "Выберите движок обучения")
        if values.get("engine") == "tfidf" and values.get("category"):
            self.add_error("category", "TF-IDF — общая многометочная модель")
        if values.get("engine") in {"setfit", "rubert", "rubert-multitask"} and not values.get("category"):
            self.add_error("category", "Выберите категорию")
        return values


def selected_examples(dataset_id, include_added=False):
    rows = TrainingExample.objects.filter(Q(dataset__isnull=True) | Q(dataset__purpose="training"))
    if dataset_id:
        selection = Q(dataset_id=dataset_id)
        if include_added:
            selection |= Q(dataset_id__isnull=True)
        rows = rows.filter(selection)
    return rows


def corpus(dataset_id, include_added=False, *, span_category=None, capture=False):
    rows = selected_examples(dataset_id, include_added).filter(approved=True)
    rows = rows.order_by("pk")[:10001]
    if span_category:
        from records.span_review import annotated_rows
        # Span writers lock the example before updating its separate Setting.
        # Release these locks as soon as the worker has captured both values.
        if capture:
            with transaction.atomic():
                rows = list(rows.select_for_update(of=("self",)))
                result = annotated_rows(rows, span_category)
        else:
            result = annotated_rows(list(rows), span_category)
    elif capture:
        rows = list(rows)
        result = [{"text": r.text, "labels": r.labels} for r in rows]
    else:
        result = list(rows.values("text", "labels"))
    if not 30 <= len(result) <= 10000:
        raise ValueError(f"Нужно 30–10000 утверждённых примеров; выбрано: {len(result)}")
    if capture:
        from app.ml import group_hash
        return result, [(r.pk, r.training_revision, group_hash(value["text"])) for r, value in zip(rows, result)]
    return result


def corpus_summary(rows, category_id=None):
    """Match the worker's text normalization and binary label semantics."""
    groups = {}
    conflicts = set()
    total = 0
    for row in rows:
        total += 1
        key = hashlib.sha256(re.sub(r"\s+", " ", row["text"]).strip().lower().encode()).hexdigest()
        label = category_id in row["labels"] if category_id else tuple(sorted(row["labels"]))
        if key in groups and groups[key] != label:
            conflicts.add(key)
        groups[key] = label
    positive = sum(value is True for key, value in groups.items() if key not in conflicts) if category_id else None
    negative = sum(value is False for key, value in groups.items() if key not in conflicts) if category_id else None
    categories = len({label for labels in groups.values() for label in labels}) if not category_id else None
    return {"approved": total, "distinct": len(groups), "duplicates": total - len(groups), "categories": categories,
            "positive": positive, "negative": negative, "conflicts": len(conflicts),
            "binary": bool(category_id), "over_limit": total > 10000}


def training_summary(values):
    dataset = values.get("dataset")
    rows = selected_examples(dataset.pk if dataset else None, values.get("include_added", False))
    category = values.get("category") if values.get("engine") in {"rubert", "setfit", "rubert-multitask"} else None
    pending = rows.filter(approved=False).count()
    approved = rows.filter(approved=True)
    count = approved.count()
    if count > 10000:
        return {"approved": count, "over_limit": True, "pending": pending,
                "binary": bool(category), "category": category.name if category else ""}
    if category and values.get("engine") == "rubert-multitask":
        from records.span_review import annotated_rows
        annotated = annotated_rows(approved, category.pk)
        stats = corpus_summary(annotated, category.pk)
        stats["span_count"] = sum(bool(r["threat_spans"]) for r in annotated)
        stats["complete_count"] = sum(r["span_annotation_status"] == "complete" for r in annotated)
    else:
        stats = corpus_summary(approved.order_by("pk").values("text", "labels").iterator(chunk_size=32),
                               category.pk if category else None)
    stats.update(pending=pending, category=category.name if category else "")
    return stats


def validate_corpus_summary(stats):
    if stats["over_limit"]:
        raise ValueError("Выберите не более 10000 подтверждённых примеров.")
    if stats["conflicts"]:
        raise ValueError("Найдены противоречивые метки одинаковых текстов. Исправьте разметку.")
    if stats["distinct"] < 30:
        raise ValueError(f'Нужно минимум 30 разных подтверждённых текстов; выбрано: {stats["distinct"]}.')
    if not stats["binary"] and stats["categories"] < 2:
        raise ValueError("Для общей модели нужны как минимум две разные метки.")
    if stats["binary"] and min(stats["positive"], stats["negative"]) < 6:
        raise ValueError(f'Нужно минимум 6 положительных и 6 отрицательных примеров. '
                         f'Выбрано: {stats["positive"]} положительных, {stats["negative"]} отрицательных.')


def train_job(job):
    expected = "training.model" if job.payload["engine"] == "tfidf" else "training.neural"
    if job.kind != expected:
        raise ValueError("Training engine/queue mismatch")
    # Heavy libraries are loaded only by the dedicated training worker.
    multi = job.payload["engine"] == "rubert-multitask"
    rows, revisions = corpus(job.payload.get("dataset_id"), job.payload.get("include_added", False),
                             span_category=job.payload["category_id"] if multi else None, capture=True)
    snapshot = snapshot_hash(rows)
    if snapshot != job.payload["snapshot_sha"]:
        raise ValueError("Training corpus changed; queue a new training job")
    engine = job.payload["engine"]
    parent = None
    if job.payload.get("parent_model_id"):
        parent = MLModel.objects.filter(pk=job.payload["parent_model_id"]).first()
        if (parent is None or parent.engine != engine or parent.category_id != job.payload.get("category_id")
                or hashlib.sha256(bytes(parent.artifact)).hexdigest() != job.payload["parent_artifact_sha256"]):
            raise ValueError("Исходная модель удалена или изменена; создайте новое задание")
    options = {"parent_artifact": bytes(parent.artifact), "parent_metrics": parent.metrics} if parent else {}
    if engine == "tfidf":
        from app.ml import train

        artifact, metrics, eligible = train(rows, job.payload["min_f1"], **options)
    elif multi:
        from app.ml_multitask_train import train_multitask

        artifact, metrics, eligible = train_multitask(
            rows, engine, job.payload["category_id"], job.payload["min_f1"],
            mode=job.payload["head_mode"], **options)
    else:
        from app.ml_engines import train_binary

        artifact, metrics, eligible = train_binary(rows, engine, job.payload["category_id"], job.payload["min_f1"], **options)
    metrics = {**metrics, "dataset_snapshot_sha": snapshot, "artifact_sha256": hashlib.sha256(artifact).hexdigest(),
               "dataset_id": job.payload.get("dataset_id"), "training_job": str(job.pk),
               "training_mode": "finetune" if parent else "new", "include_added": job.payload.get("include_added", False),
               "parent_model_id": parent.pk if parent else None, "parent_model_name": parent.name if parent else None,
               "parent_artifact_sha256": job.payload.get("parent_artifact_sha256")}
    # Each selected text group has one role; parent history is disjoint and
    # continuation_groups keeps existing group assignments unchanged.
    roles = {key: role for role in ("train", "validation", "test")
             for key in metrics.get("split_group_hashes", {}).get(role, [])}
    representatives = {key: pk for pk, _, key in revisions}
    metrics["example_history_recorded"] = all(key in roles for _, _, key in revisions)
    with transaction.atomic():
        locked_current(job.pk, job.token)
        dataset_id = job.payload.get("dataset_id")
        dataset = MLDataset.objects.select_for_update().filter(pk=dataset_id).first() if dataset_id else None
        model = MLModel.objects.create(
            name=job.payload["name"], engine=engine, category_id=job.payload.get("category_id"),
            dataset=dataset, artifact=artifact, metrics=metrics, eligible=eligible, active=False,
        )
        # A concurrent deletion must not prevent publication of a completed
        # model. Changed examples keep the revision actually used, not today's.
        existing = set(TrainingExample.objects.select_for_update().filter(
            pk__in=[pk for pk, _, _ in revisions]).order_by("pk").values_list("pk", flat=True))
        TrainingExampleUse.objects.bulk_create([
            TrainingExampleUse(example_id=pk, model=model, revision=revision, role=roles[key] if representatives[key] == pk else "duplicate")
            for pk, revision, key in revisions if pk in existing and key in roles
        ], batch_size=500)
        Audit.objects.create(actor="training", action="model_trained", target=model.pk,
                             details={"job": str(job.pk), "snapshot": snapshot, "eligible": eligible})
        finish(job.pk, job.token, {"model_id": model.pk, "eligible": eligible})


@transaction.atomic
def model_action(actor, model_id, action):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('ml-publication'))")
    row = get_object_or_404(MLModel.objects.select_for_update().defer('artifact'), pk=model_id)
    before = list(MLModel.objects.filter(category_id=row.category_id, engine=row.engine, active=True).values_list("pk", flat=True))
    if action in {"publish", "rollback"}:
        if row.metrics.get('smoke_only'):
            raise ValueError("Smoke-модели запрещены в правилах")
        # Publication is additive; explicit rule bindings are independent of active.
        row.active = True
        row.save(update_fields=["active"])
    elif action == "deactivate":
        row.active = False
        row.save(update_fields=["active"])
    elif action == "delete":
        if row.active:
            raise ValueError("Активную модель удалить нельзя")
        row.delete()
    else:
        raise ValueError("Неизвестное действие")
    Audit.objects.create(actor=actor.pk, action="model_" + action, target=model_id,
                         details={"previous_active": before, "inference_enabled": False})


class ModelRenameForm(forms.Form):
    name = forms.CharField(max_length=160, label="Название модели")


@transaction.atomic
def rename_model(actor, model_id, name):
    if not actor.has_perm("identity.administer"):
        raise PermissionError("Недостаточно прав")
    form = ModelRenameForm({"name": name})
    if not form.is_valid():
        raise ValueError("Укажите название модели от 1 до 160 символов.")
    row = get_object_or_404(MLModel.objects.select_for_update().only("id", "name"), pk=model_id)
    name = form.cleaned_data["name"]
    if name != row.name:
        before = row.name
        # Update the display name only; no binary artifact read/write.
        MLModel.objects.filter(pk=row.pk).update(name=name)
        Audit.objects.create(actor=actor.pk, action="model_rename", target=row.pk,
                             details={"before": before, "after": name})


class ManualExampleForm(LabelForm):
    text = forms.CharField(min_length=10, max_length=100000, label="Текст примера", widget=forms.Textarea)
    field_order = ("text", "labels", "approved")


@transaction.atomic
def add_example(actor, values):
    text = values["text"]
    digest = hashlib.sha256(re.sub(r"\s+", " ", text).strip().lower().encode()).hexdigest()
    example = TrainingExample.objects.create(
        text=text, source="manual", labels=values["labels"], group_sha=digest, approved=values["approved"],
        reviewed_by_ref_id=actor.pk if values["approved"] else None,
    )
    Audit.objects.create(actor=actor.pk, action="ml_label", target=example.pk, details={"sha256": digest})


@transaction.atomic
def remove_example(actor, identifier):
    example = get_object_or_404(TrainingExample.objects.only("id", "dataset_id", "source"), pk=identifier)
    if example.dataset_id:
        update_dataset(actor, example.dataset_id, "delete_example", identifier)
    else:
        example = get_object_or_404(TrainingExample.objects.select_for_update(), pk=identifier)
        example.delete()
        Audit.objects.create(actor=actor.pk, action="ml_example_delete", target=identifier,
                             details={"source": example.source})


def queue_training(actor, values):
    parent = values.get("parent_model") if values.get("mode") == "finetune" else None
    if values.get("mode") == "finetune" and not parent:
        raise ValueError("Выберите исходную модель")
    engine = parent.engine if parent else values["engine"]
    category = parent.category if parent else values["category"]
    if engine not in {"tfidf", "rubert", "setfit", "rubert-multitask"} or (engine != "tfidf" and not category):
        raise ValueError("Некорректный движок или категория")
    dataset_id = values["dataset"].pk if values["dataset"] else None
    multi = engine == "rubert-multitask"
    rows = corpus(dataset_id, values.get("include_added", False),
                  span_category=category.pk if multi else None)
    if multi:
        if any(not row["text"].strip() for row in rows):
            raise ValueError("После подготовки остались пустые примеры. Проверьте выборку.")
        from app.span_review import training_mode
        training_mode(values.get("head_mode") or "auto", bool(parent), rows)
    validate_corpus_summary(corpus_summary(rows, category.pk if engine != "tfidf" else None))
    with transaction.atomic():
        kind = "training.model" if engine == "tfidf" else "training.neural"
        job = enqueue(kind, {
            "name": values["name"], "engine": engine, "dataset_id": dataset_id,
            "category_id": category.pk if category else None,
            "head_mode": values.get("head_mode") or "auto",
            "min_f1": values["min_f1"], "snapshot_sha": snapshot_hash(rows),
            "include_added": values.get("include_added", False), "parent_model_id": parent.pk if parent else None,
            "parent_artifact_sha256": parent.artifact_sha256 if parent else None,
        }, "training:" + uuid4().hex)
        Audit.objects.create(actor=actor.pk, action="model_training_requested", target=str(job.pk),
                             details={"parent_model_id": parent.pk if parent else None, "examples": len(rows)})


class ReviewExampleForm(LabelForm):
    def clean_labels(self):
        labels = super().clean_labels()
        if Category.objects.filter(active=True, pk__in=labels).count() != len(labels):
            raise forms.ValidationError("Выберите действующие категории.")
        return labels


@transaction.atomic
def review_example(actor, identifier, values):
    if not (actor.has_perm("identity.investigate") and actor.has_perm("identity.view_originals")):
        raise PermissionError("Недостаточно прав")
    row = get_object_or_404(TrainingExample.objects.select_for_update(), pk=identifier, dataset__isnull=True)
    before = {"labels": row.labels, "approved": row.approved}
    labels = sorted(set(values["labels"]))
    if (not 1 <= len(labels) <= 20 or ("NORMAL" in labels and len(labels) != 1)
            or Category.objects.filter(active=True, pk__in=labels).count() != len(labels)):
        raise ValueError("Выберите действующие категории.")
    row.labels = labels
    row.approved = values["approved"]
    row.reviewed_by_ref_id = actor.pk if row.approved else None
    row.save(update_fields=["labels", "approved", "reviewed_by_ref"])
    Audit.objects.create(actor=actor.pk, action="ml_example_review", target=row.pk,
                         details={"before": before, "labels": row.labels, "approved": row.approved})


@transaction.atomic
def approve_examples(actor, identifiers, *, approved=True):
    if not (actor.has_perm("identity.investigate") and actor.has_perm("identity.view_originals")):
        raise PermissionError("Недостаточно прав")
    ids = list(dict.fromkeys(identifiers))
    if not 1 <= len(ids) <= 50 or any(not key or len(key) > 36 for key in ids):
        raise ValueError("Выберите от 1 до 50 примеров на странице.")
    rows = list(TrainingExample.objects.select_for_update().filter(pk__in=ids, dataset__isnull=True)
                .only("pk", "approved", "labels").order_by("pk"))
    if len(rows) != len(ids):
        raise ValueError("Выбранные примеры недоступны. Примеры из датасетов проверяются в разделе наборов данных.")
    changed = [row for row in rows if row.approved != approved]
    if approved and changed:
        valid = set(Category.objects.filter(active=True).values_list("pk", flat=True))
        for row in changed:
            labels = row.labels
            if not (isinstance(labels, list) and 1 <= len(labels) <= 20 and
                    all(isinstance(label, str) and label in valid for label in labels) and
                    ("NORMAL" not in labels or len(labels) == 1)):
                raise ValueError("В выбранных примерах есть недоступные или некорректные метки. Исправьте разметку.")
    TrainingExample.objects.filter(pk__in=[row.pk for row in changed]).update(
        approved=approved, reviewed_by_ref_id=actor.pk if approved else None)
    Audit.objects.bulk_create([Audit(actor=actor.pk, action="ml_example_review", target=row.pk,
                                    details={"approved": approved, "bulk": True}) for row in changed])
    return len(changed)


@transaction.atomic
def remove_examples(actor, identifiers):
    if not (actor.has_perm("identity.administer") and actor.has_perm("identity.investigate")
            and actor.has_perm("identity.view_originals")):
        raise PermissionError("Недостаточно прав")
    ids = list(dict.fromkeys(identifiers))
    if not 1 <= len(ids) <= 50 or any(not key or len(key) > 36 for key in ids):
        raise ValueError("Выберите от 1 до 50 примеров на странице.")
    selected = TrainingExample.objects.filter(pk__in=ids)
    datasets = set(selected.exclude(dataset__isnull=True).values_list("dataset_id", flat=True))
    list(MLDataset.objects.select_for_update().filter(pk__in=datasets).order_by("pk"))
    rows = list(selected.select_for_update().only("id", "dataset_id", "source").order_by("pk"))
    if len(rows) != len(ids) or any(row.dataset_id and row.dataset_id not in datasets for row in rows):
        raise ValueError("Выбор изменился; обновите список.")
    selected.delete()
    from records.bulk_training import refresh_datasets
    refresh_datasets(datasets)
    Audit.objects.bulk_create([Audit(actor=actor.pk, action="ml_example_delete", target=row.pk,
                                    details={"source": row.source, "bulk": True}) for row in rows])


def training_states(samples, model_id=""):
    uses = TrainingExampleUse.objects.filter(example_id=OuterRef("pk"))
    models = MLModel.objects.all()
    if model_id:
        uses = uses.filter(model_id=model_id)
        models = models.filter(pk=model_id)
        if not models.exists():
            return samples.annotate(training_state=Value("unknown", output_field=CharField()))
    current = uses.filter(revision=OuterRef("training_revision"))
    legacy = models.exclude(metrics__contains={"example_history_recorded": True}).order_by("-created_at").values_list("created_at", flat=True).first()
    cases = [
        When(Exists(current.filter(role="train")), then=Value("trained")),
        When(Exists(current.filter(role__in=["validation", "test"])), then=Value("evaluation")),
        When(Exists(current.filter(role="duplicate")), then=Value("duplicate")),
        When(Exists(uses), then=Value("changed")),
    ]
    if legacy:
        cases.append(When(created_at__lte=legacy, then=Value("unknown")))
    return samples.annotate(training_state=Case(*cases, default=Value("new"), output_field=CharField()))


def example_filters(request):
    return {"category": request.GET.get("category", "")[:64],
            "source": request.GET.get("source", "")[:80],
            "approval": request.GET.get("approval", "")[:16],
            "training_state": request.GET.get("training_state", "")[:16],
            "training_model": request.GET.get("training_model", "")[:36],
            "sort": request.GET.get("sort", "")[:16]}


def filtered_examples(filters):
    samples = TrainingExample.objects.all()
    if filters["category"]:
        samples = samples.filter(labels__contains=[filters["category"]])
    if filters["source"]:
        samples = samples.filter(source=filters["source"])
    if filters["approval"] in {"approved", "pending"}:
        samples = samples.filter(approved=filters["approval"] == "approved")
    samples = training_states(samples, filters.get("training_model", ""))
    if filters.get("training_state") in {"trained", "evaluation", "duplicate", "changed", "unknown", "new"}:
        samples = samples.filter(training_state=filters["training_state"])
    return samples


def examples_url(request, *, page=True):
    from urllib.parse import urlencode
    params = {"tab": "examples", **{k: v for k, v in example_filters(request).items() if v}}
    if page and request.GET.get("page", "").isdecimal():
        params["page"] = request.GET["page"]
    return reverse("models-page") + "?" + urlencode(params)


def tab_redirect(tab):
    response = redirect("models-page")
    response["Location"] += "?tab=" + tab
    return response


@require_http_methods(["GET", "POST"])
def models(request):
    denied = access(request)
    if denied is not None:
        return denied
    admin = request.user.has_perm("identity.administer")
    can_label = request.user.has_perm("identity.investigate") and request.user.has_perm("identity.view_originals")
    tab = request.GET.get("tab", "models")
    if tab in {"examples", "label"} and not can_label:
        return HttpResponseForbidden("Требуется доступ к обучающим примерам")
    action = request.POST.get("action", "")
    if (request.method == "GET" and "spans" in request.GET) or action in {
            "span_save", "span_preview", "span_import", "span_export"}:
        if not can_label:
            return HttpResponseForbidden("Требуется доступ к обучающим примерам")
        from records.span_review import handle
        return handle(request, examples_url(request))
    train_form = example_form = label_form = review_form = review_row = None
    preview_stats = None
    rename_form = rename_row = None
    error = ""
    if request.method == "POST":
        if action in {"review_example", "approve_examples", "unapprove_examples"}:
            if not can_label:
                return HttpResponseForbidden("Требуется доступ к обучающим примерам")
            tab = "examples"
            if action in {"approve_examples", "unapprove_examples"}:
                try:
                    approve_examples(request.user, request.POST.getlist("example_ids"),
                                     approved=action == "approve_examples")
                except ValueError as exc:
                    error = str(exc)
                else:
                    return redirect(examples_url(request))
            else:
                review_row = get_object_or_404(TrainingExample, pk=request.POST.get("example_id"), dataset__isnull=True)
                review_form = ReviewExampleForm(request.POST, initial={"labels": review_row.labels})
                if review_form.is_valid():
                    try:
                        review_example(request.user, review_row.pk, review_form.cleaned_data)
                    except ValueError as exc:
                        review_form.add_error(None, str(exc))
                    else:
                        return redirect(examples_url(request))
        elif action == "example":
            if not can_label:
                return HttpResponseForbidden("Требуется доступ к обучающим примерам")
            tab = "label"
            example_form = ManualExampleForm(request.POST)
            if example_form.is_valid():
                add_example(request.user, example_form.cleaned_data)
                return tab_redirect("examples")
        else:
            denied = admin_access(request)
            if denied is not None:
                return denied
            if action == "create_label":
                if not can_label:
                    return HttpResponseForbidden("Требуется доступ к обучающим примерам")
                tab = "label"
                label_form = TrainingLabelForm(request.POST)
                if label_form.is_valid():
                    with transaction.atomic():
                        # Keep label identities independent of detection categories.
                        row = Category.objects.create(pk="CUSTOM_" + uuid4().hex, mode="label",
                            group_name="ML-разметка", active=True, **label_form.cleaned_data)
                        Audit.objects.create(actor=request.user.pk, action="training_label_create", target=row.pk)
                    return tab_redirect("label")
            elif action in {"train", "preview_training"}:
                denied = access(request, originals=True)
                if denied is not None:
                    return denied
                tab = "training"
                train_form = TrainingForm(request.POST, preview=action == "preview_training")
                if train_form.is_valid():
                    if action == "preview_training":
                        preview_stats = training_summary(train_form.cleaned_data)
                    else:
                        try:
                            queue_training(request.user, train_form.cleaned_data)
                        except ValueError as exc:
                            preview_stats = training_summary(train_form.cleaned_data)
                            train_form.add_error(None, str(exc))
                        else:
                            return tab_redirect(tab)
            elif action in {"delete_example", "delete_examples"}:
                denied = access(request, originals=True)
                if denied is not None:
                    return denied
                try:
                    if action == "delete_examples":
                        remove_examples(request.user, request.POST.getlist("example_ids"))
                    else:
                        remove_example(request.user, request.POST.get("example_id"))
                except (ValueError, PermissionError) as exc:
                    tab, error = "examples", str(exc)
                else:
                    return redirect(examples_url(request))
            elif action == "rename_model":
                tab = "models"
                rename_row = get_object_or_404(MLModel.objects.only("id", "name"), pk=request.POST.get("model_id"))
                rename_form = ModelRenameForm(request.POST)
                if rename_form.is_valid():
                    rename_model(request.user, rename_row.pk, rename_form.cleaned_data["name"])
                    return tab_redirect("models")
            elif action in {"onnx_export", "inference_backend"}:
                tab = "models"
                model_id = request.POST.get("model_id")
                get_object_or_404(MLModel.objects.only("pk"), pk=model_id)
                from records.onnx_models import queue_export, select_backend
                try:
                    if action == "onnx_export":
                        if not request.user.has_perm("identity.view_originals"):
                            return HttpResponseForbidden("Требуется доступ к контрольным примерам")
                        queue_export(request.user, model_id)
                    else:
                        select_backend(request.user, model_id, request.POST.get("backend"),
                                       acknowledge=request.POST.get("acknowledge") == "1")
                except ValueError as exc:
                    error = str(exc)
                else:
                    return redirect(reverse("models-page") + "?tab=models&metrics=" + model_id)
            elif action in {"publish", "rollback", "deactivate", "delete"}:
                try:
                    model_action(request.user, request.POST.get("model_id"), action)
                except ValueError as exc:
                    error = str(exc)
                else:
                    return tab_redirect("models")
            else:
                return HttpResponseBadRequest("Неизвестное действие")
    if tab == "training" and admin and request.user.has_perm("identity.view_originals") and request.GET.get("new"):
        mode = "finetune" if request.GET.get("mode") == "finetune" else "new"
        if train_form is None:
            initial = {"mode": mode, "parent_model": request.GET.get("parent")}
            if request.GET.get("dataset") and MLDataset.objects.filter(pk=request.GET["dataset"], purpose="training").exists():
                initial.update(dataset=request.GET["dataset"], include_added=False)
            if mode == "finetune" and initial["parent_model"]:
                parent = MLModel.objects.filter(pk=initial["parent_model"]).only("name").first()
                if parent:
                    initial["name"] = parent.name[:85] + " — дообучение"
            train_form = TrainingForm(initial=initial)
    if tab == "label" and admin:
        label_form = label_form or TrainingLabelForm()
    if tab == "label" and request.GET.get("new"):
        example_form = example_form or ManualExampleForm(initial={"approved": True})
    if request.method == "GET" and tab == "models" and request.GET.get("rename") and not request.GET.get("metrics"):
        if not admin:
            return HttpResponseForbidden("Недостаточно прав")
        rename_row = get_object_or_404(MLModel.objects.only("id", "name"), pk=request.GET["rename"])
        rename_form = ModelRenameForm(initial={"name": rename_row.name})
    active = MLModel.objects.filter(active=True)
    rows = MLModel.objects.select_related("category").defer("artifact").order_by("-created_at", "-pk")
    context = {"bulk_training_notice": getattr(request, "session", {}).pop("bulk_training_notice", ""), "tab": tab, "admin": admin, "can_label": can_label, "train_form": train_form,
               "example_form": example_form, "error": error, "active_count": active.count(), "ml_status": ml_status()}
    context.update(rename_form=rename_form, rename_row=rename_row)
    if tab == "label":
        context["training_labels"] = Category.objects.filter(mode="label").order_by("name")
        context["label_form"] = label_form
    if tab == "examples":
        if request.method == "GET" and request.GET.get("edit"):
            review_row = get_object_or_404(TrainingExample, pk=request.GET["edit"], dataset__isnull=True)
            review_form = ReviewExampleForm(initial={"labels": review_row.labels, "approved": review_row.approved})
        names = dict(Category.objects.order_by("name").values_list("pk", "name"))
        if admin:
            context["span_categories"] = Category.objects.filter(active=True).exclude(mode="label").order_by("name")
        filters = example_filters(request)
        samples = filtered_examples(filters)
        counts = samples.aggregate(total=Count("pk"), approved=Count("pk", filter=Q(approved=True)))
        counts["pending"] = counts["total"] - counts["approved"]
        ordering = ["training_state", "-created_at", "-pk"] if filters["sort"] == "training" else ["-created_at", "-pk"]
        page = Paginator(samples.defer("text").annotate(preview=Left("text", 281)).select_related("source_incident").order_by(*ordering), 50).get_page(request.GET.get("page"))
        for sample in page:
            sample.label_names = [names.get(label, label) for label in sample.labels]
            sample.original_message_id = sample.source_message_id or (sample.source_incident.message_id if sample.source_incident else None)
        from records.span_review import review_fragments
        context["review_fragments"] = review_fragments(review_row) if review_row else []
        context["training_models"] = MLModel.objects.only("pk", "name", "engine", "created_at").order_by("-created_at")
        context.update(examples=page, example_counts=counts, example_filters=filters,
                       selectable_examples=bool(page.object_list),
                       example_categories=list(names.items()),
                       example_sources=TrainingExample.objects.order_by("source").values_list("source", flat=True).distinct(),
                       examples_url=examples_url(request), review_form=review_form, review_row=review_row,
                       pagination_query=examples_url(request, page=False).split("?", 1)[1])
    elif tab == "training":
        context["approved_count"] = selected_examples(None).filter(approved=True).count()
        context["pending_count"] = selected_examples(None).filter(approved=False).count()
        context["preview_stats"] = preview_stats
        context["jobs"] = WorkItem.objects.filter(kind__in=["training.model", "training.neural"]).order_by("-created_at")[:30]
    elif tab == "quality":
        context["active_models"] = rows.filter(active=True)[:100]
    else:
        context["models"] = rows[:100]
        metric_id = (request.POST.get("model_id") if action in {"onnx_export", "inference_backend"}
                     else request.GET.get("metrics"))
        if metric_id:
            metric_model = get_object_or_404(rows, pk=metric_id)
            context["metric_model"] = metric_model
            from records.onnx_models import SUPPORTED, technically_ready, selection_warnings
            if metric_model.engine in SUPPORTED:
                context["onnx_supported"] = not metric_model.metrics.get("smoke_only")
                context["onnx_job"] = WorkItem.objects.filter(kind="models.onnx_export",
                    payload__model_id=metric_model.pk).order_by("-created_at").first()
                variant = (metric_model.inference_config or {}).get("onnx", {})
                context["onnx_ready"] = bool(variant.get("sha256") and technically_ready(variant.get("validation", {})))
                if context["onnx_ready"]:
                    context["onnx_warnings"] = selection_warnings(metric_model)
    # Training validation is an ordinary form response, not a failed navigation.
    # Keep the bound modal (including its input and all errors) visible.
    status = 400 if request.method == "POST" and action not in {"train", "preview_training"} else 200
    return render(request, "records/models.html", context, status=status)
