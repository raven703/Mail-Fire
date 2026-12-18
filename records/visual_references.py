"""Visual library, explicit probe/search and protected raster endpoints."""
import base64
import hashlib
import json
from uuid import uuid4

from django import forms
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_GET, require_POST

from app.visual_vectors import MODEL
from pipeline.models import WorkItem
from pipeline.parser_client import call
from pipeline.services import enqueue
from records.models import Attachment, Audit, Blob, Message, Reference, Setting, VisualIndex
from records.operations import admin_access
from records.workspace import access

TYPES = [("passport_ru", "Паспорт гражданина РФ"), ("document","Другой тип документа"),
         ("stamp","Печать / штамп"), ("letterhead","Фирменный бланк"),
         ("logo","Логотип"), ("image","Другое изображение")]
METHODS = [("vector","Похожие изображения (для типов документов)"),
           ("combined","Похожие изображения с проверкой деталей (для печатей и логотипов)")]
THRESHOLD_HELP = ("Начните с 0,85. Меньшее значение находит больше похожих изображений, "
                  "но может давать лишние совпадения. Большее значение требует большего сходства. "
                  "Это не вероятность утечки и не оценка риска.")
KIND_HELP = ("Выберите, что нужно находить. Для паспорта любого владельца выберите «Паспорт гражданина РФ»: "
             "результат относится к существующей категории паспортов. Остальные типы относятся к эталонным документам.")
METHOD_HELP = ("Для паспортов и других бланков обычно достаточно поиска похожих изображений. "
               "Проверка деталей строже и подходит для конкретных печатей и логотипов.")
MAX_QUERY = 4*1024**2


class VisualSettingsForm(forms.Form):
    enabled = forms.BooleanField(required=False,label="Автоматически проверять письма по активным визуальным эталонам",
        help_text="При совпадении создаётся находка для оценки политиками. Сохранённые эталоны не удаляются при отключении.")
    index_all = forms.BooleanField(required=False,label="Готовить изображения для поиска по архиву, даже если эталонов нет",
        help_text="Создаёт поисковый индекс при обработке новых писем. Не проверяет старый архив автоматически. Увеличивает нагрузку и размер базы.")


class SampleForm(forms.Form):
    file = forms.FileField(label="Файл с образцом", help_text="Рекомендуется JPG, PNG или PDF. Также поддерживаются TIFF, WebP и извлекаемые изображения из офисных документов. Используйте обезличенный образец.")
    page = forms.IntegerField(min_value=1,max_value=200,initial=1,label="Номер страницы или изображения",
        help_text="Для отдельной картинки оставьте 1. Для PDF укажите страницу с нужным образцом, для офисного файла — номер извлечённого изображения.")
    crop = forms.CharField(required=False,widget=forms.HiddenInput,initial="")

    def clean_file(self):
        value = self.cleaned_data["file"]
        if value is None:
            return None
        if not 0 < value.size <= settings.MICE_MAX_MESSAGE_BYTES:
            raise forms.ValidationError("Файл превышает лимит загрузки.")
        return value

    def clean_crop(self):
        raw = self.cleaned_data["crop"]
        if not raw:
            return None
        try:
            box = json.loads(raw)
            if (not isinstance(box,list) or len(box)!=4 or
                    any(type(v) not in (int,float) or not 0<=v<=1 for v in box) or
                    box[0]>=box[2] or box[1]>=box[3]):
                raise ValueError()
            return box
        except (ValueError,TypeError):
            raise forms.ValidationError("Некорректная область изображения.")


class VisualReferenceForm(SampleForm):
    name = forms.CharField(max_length=160,label="Название эталона")
    kind = forms.ChoiceField(choices=[("", "Выберите тип"), *TYPES],label="Что искать",help_text=KIND_HELP)
    method = forms.ChoiceField(choices=METHODS,label="Способ сравнения",initial="vector",help_text=METHOD_HELP)
    threshold = forms.FloatField(min_value=.5,max_value=1,initial=.85,label="Минимальное сходство (0,5–1)",help_text=THRESHOLD_HELP)
    enabled = forms.BooleanField(required=False,initial=True,label="Использовать этот образец при автоматической проверке писем")


class SearchForm(SampleForm):
    method = forms.ChoiceField(required=False, initial="auto", label="Метод пробного прогона",
        choices=[("auto", "Автоматически / поиск по архиву"), ("vector", "DINOv2 — только векторы"),
                 ("combined", "DINOv2 + OpenCV"), ("russian_docs", "RussianDocsOCR (без эталона)")])
    classifier_threshold = forms.FloatField(required=False, min_value=0, max_value=1, initial=.2,
        label="Порог RussianDocsOCR", help_text="Экспериментальная оценка, не вероятность. Только для RussianDocsOCR.")
    threshold = forms.FloatField(required=False,min_value=.5,max_value=1,initial=.85,label="Минимальное сходство (0,5–1)",help_text=THRESHOLD_HELP)
    reference = forms.ModelChoiceField(queryset=Reference.objects.none(),required=False,
        label="Задача поиска",empty_label="Найти похожие изображения в письмах",
        help_text="Оставьте поиск по письмам или выберите сохранённый эталон для пробной проверки загруженного файла.")

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["reference"].queryset = Reference.objects.filter(fingerprint__has_key="visual_template").order_by("name","pk")

    def clean(self):
        values = super().clean()
        method = values.get("method") or "auto"
        if method in {"vector", "combined"} and not values.get("reference"):
            self.add_error("reference", "Для прогона DINOv2 выберите эталон.")
        if method != "russian_docs" and values.get("threshold") is None:
            values["threshold"] = .85
        return values


class ReferenceSettingsForm(SampleForm):
    file = forms.FileField(required=False, label="Заменить исходное изображение",
        help_text="Новый файл нужен только для замены исходника или восстановления старого эталона.")
    page = forms.IntegerField(min_value=1,max_value=200,initial=1,required=False,label="Страница нового файла")
    name = forms.CharField(max_length=160,label="Название")
    kind = forms.ChoiceField(choices=[("", "Выберите тип"), *TYPES],label="Что искать",help_text=KIND_HELP)
    method = forms.ChoiceField(choices=METHODS,label="Способ сравнения",help_text=METHOD_HELP)
    threshold = forms.FloatField(min_value=.5,max_value=1,label="Минимальное сходство (0,5–1)",help_text=THRESHOLD_HELP)
    enabled = forms.BooleanField(required=False,label="Использовать этот образец при автоматической проверке писем")


def raster(raw,name,page,crop=None,mime=""):
    opts = {"name":name[:400],"start":page-1,"count":1,"mime":mime[:100]}
    if crop is not None:
        opts["crop"]=crop
    result = call("visual_pages",raw,json.dumps(opts,ensure_ascii=False))
    if not result.get("pages") or result["pages"][0]["index"] != page-1:
        raise ValueError("Не удалось получить выбранную страницу: "+", ".join(result.get("errors",[]))[:200])
    value = result["pages"][0]
    image = base64.b64decode(value["image"],validate=True)
    if not image.startswith(b"\xff\xd8") or not 0<len(image)<=MAX_QUERY:
        raise ValueError("Некорректное изображение или превышен лимит.")
    return image,value


def sample(values):
    file = values["file"]
    return raster(file.read(settings.MICE_MAX_MESSAGE_BYTES+1),file.name,values["page"],values["crop"],getattr(file,"content_type","") or "")


def error_message(exc):
    from pipeline.parser_errors import ParserError
    if isinstance(exc,ParserError):
        return "Parser недоступен или отклонил запрос: "+exc.reason
    if isinstance(exc,ValueError):
        return str(exc)[:300] if str(exc).startswith(("Не удалось","Некорректное")) else "Некорректный файл или параметры обработки."
    return "Изображение не обработано: "+type(exc).__name__


def reference_sample(values):
    """Retain the selected full raster page, not the entire uploaded document."""
    full, _ = sample({**values, "crop": None, "page": values.get("page") or 1})
    return full, crop_sample(full, values["crop"])


def crop_sample(full, crop):
    if crop is None:
        return full
    return raster(full, "reference.jpg", 1, crop, "image/jpeg")[0]


def save_blob(raw):
    sha = hashlib.sha256(raw).hexdigest()
    Blob.objects.get_or_create(sha=sha, defaults={"data":raw,"size":len(raw)})
    return sha


def enqueue_reference(ref, actor):
    enqueue("visual.reference", {"reference_id":ref.pk,"actor":str(actor.pk)},
            "visual-reference:"+uuid4().hex, max_attempts=1)


@transaction.atomic
def save_reference(actor,values,raw,full):
    sha=save_blob(raw)
    source_sha=save_blob(full)
    spec={key:values[key] for key in ("kind","method","threshold","enabled")}
    ref=Reference.objects.create(name=values["name"],blob_sha_ref_id=sha,text="",
                                 visual_source_id=source_sha,
                                 fingerprint={"visual_template":spec,"visual_crop":values["crop"]})
    Audit.objects.create(actor=actor.pk,action="visual_reference_create",target=ref.pk,
                         details={"method":spec["method"],"kind":spec["kind"]})
    enqueue_reference(ref, actor)
    return ref


@never_cache
@require_http_methods(["GET","POST"])
def page(request):
    denied=access(request,originals=True)
    if denied is not None:
        return denied
    tab=request.GET.get("tab","visual")
    if tab not in {"visual","search"}:
        return HttpResponseBadRequest("Неизвестная вкладка")
    can_edit=request.user.has_perm("identity.investigate")
    admin=request.user.has_perm("identity.administer")
    stored=Setting.objects.filter(pk="visual_detection").first()
    options={"enabled":True,"index_all":False,**(stored.value if stored else {})}
    settings_form=VisualSettingsForm(initial=options)
    form=None
    error=""
    edit_row=None
    if tab=="visual" and request.GET.get("edit"):
        edit_row=get_object_or_404(Reference,pk=request.GET["edit"],fingerprint__has_key="visual_template")
        form=ReferenceSettingsForm(initial={"name":edit_row.name,"page":1,
            "crop":json.dumps(edit_row.fingerprint["visual_crop"]) if edit_row.fingerprint.get("visual_crop") else "",
            **edit_row.fingerprint["visual_template"]})
    elif tab=="visual" and request.GET.get("new"):
        form=VisualReferenceForm()
    elif tab=="search":
        selected=Reference.objects.filter(pk=request.GET.get("reference"),
            fingerprint__has_key="visual_template").defer("text").first() if request.GET.get("reference") else None
        form=SearchForm(initial={"reference":selected.pk if selected else None,
                                 "threshold":selected.fingerprint["visual_template"]["threshold"] if selected else .85})
    # The shared worker is a required service; the text-semantic gate does
    # not control visual jobs.
    if request.method=="POST":
        action=request.POST.get("action")
        if action in {"create","edit","delete","reindex","index_archive"}:
            denied=access(request,write=True)
            if denied is not None:
                return denied
        if action=="settings":
            denied=admin_access(request)
            if denied is not None:
                return denied
            settings_form=VisualSettingsForm(request.POST)
            if settings_form.is_valid():
                Setting.objects.update_or_create(pk="visual_detection",defaults={"value":settings_form.cleaned_data})
                Audit.objects.create(actor=request.user.pk,action="visual_settings",target="visual_detection",
                                     details=settings_form.cleaned_data)
                return redirect(reverse("visual-references")+"?tab=visual")
        elif action=="create":
            form=VisualReferenceForm(request.POST,request.FILES)
            if form.is_valid():
                try:
                    full,raw=reference_sample(form.cleaned_data)
                    save_reference(request.user,form.cleaned_data,raw,full)
                except (ValueError,RuntimeError,KeyError,TypeError) as exc:
                    form.add_error(None,error_message(exc))
                else:
                    return redirect(reverse("visual-references")+"?tab=visual")
        elif action in {"edit","delete","reindex"}:
            with transaction.atomic():
                edit_row=get_object_or_404(Reference.objects.select_for_update(),pk=request.POST.get("reference_id"),
                                           fingerprint__has_key="visual_template")
                if action=="delete":
                    denied=admin_access(request)
                    if denied is not None:
                        return denied
                    identifier=edit_row.pk
                    edit_row.delete()
                    Audit.objects.create(actor=request.user.pk,action="visual_reference_delete",target=identifier)
                    return redirect(reverse("visual-references")+"?tab=visual")
                if action=="reindex":
                    VisualIndex.objects.filter(reference=edit_row).delete()
                    enqueue("visual.reference",{"reference_id":edit_row.pk,"actor":str(request.user.pk)},
                            "visual-reference:"+uuid4().hex,max_attempts=1)
                    return redirect(reverse("visual-references")+"?tab=visual")
                form=ReferenceSettingsForm(request.POST,request.FILES)
                if form.is_valid():
                    values=form.cleaned_data
                    old_crop=edit_row.fingerprint.get("visual_crop")
                    changed=bool(values["file"]) or values["crop"] != old_crop
                    try:
                        if values["file"]:
                            full,raw=reference_sample(values)
                        elif changed:
                            if not edit_row.visual_source_id:
                                raise ValueError("Не удалось изменить область: загрузите исходный файл.")
                            full=bytes(edit_row.visual_source.data)
                            raw=crop_sample(full,values["crop"])
                    except (ValueError,RuntimeError,KeyError,TypeError) as exc:
                        form.add_error(None,error_message(exc))
                    else:
                        fields=["name","fingerprint"]
                        edit_row.name=values["name"]
                        fingerprint={**edit_row.fingerprint,
                            "visual_template":{k:values[k] for k in ("kind","method","threshold","enabled")}}
                        if changed:
                            old_sha=edit_row.blob_sha_ref_id
                            edit_row.visual_source_id=save_blob(full)
                            edit_row.blob_sha_ref_id=save_blob(raw)
                            fingerprint["visual_crop"]=values["crop"]
                            fields.extend(["visual_source","blob_sha_ref"])
                        edit_row.fingerprint=fingerprint
                        edit_row.save(update_fields=fields)
                        if changed and old_sha != edit_row.blob_sha_ref_id:
                            VisualIndex.objects.filter(reference=edit_row).delete()
                            enqueue_reference(edit_row, request.user)
                        Audit.objects.create(actor=request.user.pk,action="visual_reference_edit",target=edit_row.pk,
                                             details={"sample_changed":changed})
                        return redirect(reverse("visual-references")+"?tab=visual&edit="+edit_row.pk)
                # Browsers cannot restore an uploaded file after a validation error.
                # Never apply its selection to the previously saved source.
                if request.FILES.get("file"):
                    data=form.data.copy()
                    data["crop"]=json.dumps(edit_row.fingerprint["visual_crop"]) if edit_row.fingerprint.get("visual_crop") else ""
                    data["page"]=1
                    form.data=data
                    form.add_error(None,"Выберите новый файл и область повторно.")
        elif action=="search":
            form=SearchForm(request.POST,request.FILES)
            if form.is_valid():
                if WorkItem.objects.filter(kind="visual.search",payload__actor=str(request.user.pk),
                                           status__in=["PENDING","RUNNING"]).exists():
                    form.add_error(None,"Предыдущий поиск ещё не завершён.")
                else:
                    try:
                        raw,info=sample(form.cleaned_data)
                        ref=form.cleaned_data["reference"]
                        method = form.cleaned_data.get("method") or "auto"
                        threshold = form.cleaned_data.get("classifier_threshold") if method == "russian_docs" else form.cleaned_data["threshold"]
                        if threshold is None:
                            threshold = .2
                        job=enqueue("visual.search",{"actor":str(request.user.pk),"upload":base64.b64encode(raw).decode(),
                                    "method":method,"threshold":threshold,"reference_id":ref.pk if ref and method != "russian_docs" else None,
                                    "page":info['page'],"part":info['part']},
                                    "visual-search:"+uuid4().hex,max_attempts=1)
                    except (ValueError,RuntimeError,KeyError,TypeError) as exc:
                        form.add_error(None,error_message(exc))
                    else:
                        Audit.objects.create(actor=request.user.pk,action="visual_search",target=str(job.pk))
                        return redirect(reverse("visual-references")+"?tab=search&job="+str(job.pk))
        elif action=="index_archive":
            # Bounded batches: repeated clicks advance to the next unindexed messages.
            active=WorkItem.objects.filter(kind="visual.index",status__in=["PENDING","RUNNING"])
            if active.exists():
                error="Индексация уже выполняется."
            else:
                from django.db.models import Exists, OuterRef
                pending=Attachment.objects.filter(message_id=OuterRef("pk")).exclude(
                    visual_index__model=MODEL)
                # Unsupported text attachments must not starve the next batch.
                from django.db.models import Q
                pending=pending.filter(Q(name__iregex=r"\.(pdf|png|jpe?g|tiff?|webp|bmp|gif|docx|xlsx|pptx|odt|ods|odp|zip|eml|msg|doc|xls|ppt|rar|7z)$")|
                                       Q(mime__startswith="image/")|Q(mime="application/pdf"))
                ids=list(Message.objects.annotate(need_visual=Exists(pending)).filter(need_visual=True)
                         .order_by("created_at","pk").values_list("pk",flat=True)[:100])
                for identifier in ids:
                    enqueue("visual.index",{"message_id":identifier,"actor":str(request.user.pk)},
                            "visual-index:"+uuid4().hex,max_attempts=1)
                Audit.objects.create(actor=request.user.pk,action="visual_archive_index",target="archive",details={"count":len(ids)})
                return redirect(reverse("visual-references")+"?tab=search")
        else:
            return HttpResponseBadRequest("Неизвестное действие")
    from django.core.paginator import Paginator
    refs=Reference.objects.filter(fingerprint__has_key="visual_template").select_related("visual_index").defer("text").order_by("name","pk")
    from django.utils import timezone
    from datetime import timedelta
    results=WorkItem.objects.filter(kind="visual.search",payload__actor=str(request.user.pk),created_at__gte=timezone.now()-timedelta(minutes=30)).defer("payload").order_by("-created_at")
    job=results.filter(pk=request.GET.get("job")).first() if request.GET.get("job") else results.first()
    from pipeline.resources import service_state
    from records.models import Metric
    sample_row = Metric.objects.filter(service='semantic', values__has_key='sample_at').order_by('-created_at', '-pk').first()
    worker = service_state(sample_row, timezone.now())
    return render(request,"records/visual_references.html",{"tab":tab,"refs":Paginator(refs,50).get_page(request.GET.get("page")),
        "visual_worker_ready": worker in {'ready', 'running'}, "visual_worker_state": worker,
        "form":form,"edit_row":edit_row,"job":job,"can_edit":can_edit,"admin":admin,"error":error,
        "options":options,"settings_form":settings_form,"model":MODEL,
        "show_settings": admin and tab == "visual" and (request.GET.get("settings") == "1" or request.POST.get("action") == "settings"),

        "indexed":VisualIndex.objects.filter(attachment__isnull=False,model=MODEL,complete=True).count(),
        "partial":VisualIndex.objects.filter(attachment__isnull=False,model=MODEL,complete=False).count(),
        "archive_jobs":WorkItem.objects.filter(kind="visual.index").values("status").order_by("status").annotate(
            count=__import__("django.db.models",fromlist=["Count"]).Count("pk")),
        "pagination_query":"tab=visual"},status=400 if request.method=="POST" else 200)


@never_cache
@require_POST
def preview(request):
    denied=access(request,originals=True)
    if denied is not None:
        return denied
    form=SampleForm(request.POST,request.FILES)
    if not form.is_valid():
        return JsonResponse({"error":"Выберите документ и корректную страницу."},status=400)
    try:
        # Preview always displays the entire page, not the previously selected crop.
        values={**form.cleaned_data,"crop":None}
        image,info=sample(values)
    except (ValueError,RuntimeError,KeyError,TypeError) as exc:
        return JsonResponse({"error":error_message(exc)},status=422)
    return JsonResponse({"image":base64.b64encode(image).decode(),"width":info["width"],"height":info["height"]})


@never_cache
@require_GET
def image(request,reference_id=None,attachment_id=None):
    denied=access(request,originals=True)
    if denied is not None:
        return denied
    if reference_id:
        ref=get_object_or_404(Reference,fingerprint__has_key="visual_template",pk=reference_id)
        if request.GET.get("source") == "1":
            if not ref.visual_source_id:
                return HttpResponse("Исходная страница не сохранена", status=404)
            raw=bytes(ref.visual_source.data)
        else:
            raw=bytes(ref.blob_sha_ref.data)
    else:
        row=get_object_or_404(Attachment,pk=attachment_id)
        try:
            page=int(request.GET.get("page","1"))
            if not 1<=page<=200:
                raise ValueError("Некорректная страница")
            box=request.GET.get("box")
            crop=[float(v) for v in box.split(",")] if box else None
            if crop is not None and (len(crop)!=4 or any(not 0<=v<=1 for v in crop) or crop[0]>=crop[2] or crop[1]>=crop[3]):
                raise ValueError("Invalid crop")
            raw,_=raster(bytes(row.blob_sha_ref.data),row.name,page,crop,row.mime)
        except (ValueError,RuntimeError,KeyError,TypeError):
            return HttpResponse("Просмотр страницы недоступен",status=422)
    if not raw.startswith(b"\xff\xd8") or len(raw)>MAX_QUERY:
        return HttpResponse("Изображение недоступно",status=422)
    Audit.objects.create(actor=request.user.pk,action="visual_image_view",target=reference_id or attachment_id)
    response=HttpResponse(raw,content_type="image/jpeg")
    response["X-Content-Type-Options"]="nosniff"
    return response


@transaction.atomic
def purge_searches():
    """Temporary visual query data/results must not remain in durable jobs."""
    from django.utils import timezone
    from datetime import timedelta
    from pipeline.services import cancel
    expired = WorkItem.objects.filter(kind="visual.search", created_at__lt=timezone.now()-timedelta(minutes=30))
    for job in expired.filter(status__in=["PENDING","RUNNING"]).select_for_update(skip_locked=True).order_by("created_at")[:100]:
        cancel(job.pk)
    expired.filter(status__in=["DONE","DEAD","CANCELLED"]).exclude(payload={},output={}).update(payload={},output={})
