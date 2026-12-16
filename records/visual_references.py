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

TYPES = [("document","Тип документа"),("stamp","Печать / штамп"),
         ("letterhead","Фирменный бланк"),("logo","Логотип"),("image","Изображение")]
METHODS = [("vector","Визуальные векторы"),("combined","Векторы + OpenCV")]
MAX_QUERY = 4*1024**2


class VisualSettingsForm(forms.Form):
    enabled = forms.BooleanField(required=False,label="Визуальное обнаружение")
    index_all = forms.BooleanField(required=False,label="Индексировать все поддерживаемые изображения")


class SampleForm(forms.Form):
    file = forms.FileField(label="Документ или изображение")
    page = forms.IntegerField(min_value=1,max_value=200,initial=1,label="Страница / изображение №")
    crop = forms.CharField(required=False,widget=forms.HiddenInput,initial="")

    def clean_file(self):
        value = self.cleaned_data["file"]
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
    kind = forms.ChoiceField(choices=TYPES,label="Тип")
    method = forms.ChoiceField(choices=METHODS,label="Метод",initial="vector")
    threshold = forms.FloatField(min_value=.5,max_value=1,initial=.85,label="Минимальное сходство",
                                 help_text="Косинусное сходство, не вероятность утечки. Порог требует настройки на своих образцах.")
    enabled = forms.BooleanField(required=False,initial=True,label="Использовать в обнаружении")


class SearchForm(SampleForm):
    threshold = forms.FloatField(min_value=.5,max_value=1,initial=.85,label="Минимальное сходство")
    reference = forms.ModelChoiceField(queryset=Reference.objects.none(),required=False,
        label="Проверить эталон (необязательно)",empty_label="Поиск по индексированному архиву")

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.fields["reference"].queryset = Reference.objects.filter(fingerprint__has_key="visual_template").order_by("name","pk")


class ReferenceSettingsForm(forms.Form):
    name = forms.CharField(max_length=160,label="Название")
    kind = forms.ChoiceField(choices=TYPES,label="Тип")
    method = forms.ChoiceField(choices=METHODS,label="Метод")
    threshold = forms.FloatField(min_value=.5,max_value=1,label="Минимальное сходство")
    enabled = forms.BooleanField(required=False,label="Использовать в обнаружении")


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


@transaction.atomic
def save_reference(actor,values,raw):
    sha=hashlib.sha256(raw).hexdigest()
    Blob.objects.get_or_create(sha=sha,defaults={"data":raw,"size":len(raw)})
    spec={key:values[key] for key in ("kind","method","threshold","enabled")}
    ref=Reference.objects.create(name=values["name"],blob_sha_ref_id=sha,text="",
                                 fingerprint={"visual_template":spec})
    Audit.objects.create(actor=actor.pk,action="visual_reference_create",target=ref.pk,
                         details={"method":spec["method"],"kind":spec["kind"]})
    enqueue("visual.reference",{"reference_id":ref.pk,"actor":str(actor.pk)},
            "visual-reference:"+ref.pk,max_attempts=1)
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
    options={"enabled":False,"index_all":False,**(stored.value if stored else {})}
    settings_form=VisualSettingsForm(initial=options)
    form=None
    error=""
    edit_row=None
    if tab=="visual" and request.GET.get("edit"):
        edit_row=get_object_or_404(Reference,pk=request.GET["edit"],fingerprint__has_key="visual_template")
        form=ReferenceSettingsForm(initial={"name":edit_row.name,**edit_row.fingerprint["visual_template"]})
    elif tab=="visual" and request.GET.get("new"):
        form=VisualReferenceForm()
    elif tab=="search":
        form=SearchForm(initial={"reference":request.GET.get("reference")})
    from pipeline.inference import enabled
    worker_gate=enabled("semantic")
    if request.method=="POST":
        action=request.POST.get("action")
        if action in {"create","search","reindex","index_archive"} and not worker_gate:
            return HttpResponseBadRequest("Включите существующий semantic worker (MICE_SEMANTIC_INFERENCE_ENABLED).")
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
                    raw,_=sample(form.cleaned_data)
                    save_reference(request.user,form.cleaned_data,raw)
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
                form=ReferenceSettingsForm(request.POST)
                if form.is_valid():
                    edit_row.name=form.cleaned_data["name"]
                    edit_row.fingerprint={"visual_template":{k:form.cleaned_data[k] for k in ("kind","method","threshold","enabled")}}
                    edit_row.save(update_fields=["name","fingerprint"])
                    Audit.objects.create(actor=request.user.pk,action="visual_reference_edit",target=edit_row.pk)
                    return redirect(reverse("visual-references")+"?tab=visual&edit="+edit_row.pk)
        elif action=="search":
            form=SearchForm(request.POST,request.FILES)
            if form.is_valid():
                if WorkItem.objects.filter(kind="visual.search",payload__actor=str(request.user.pk),
                                           status__in=["PENDING","RUNNING"]).exists():
                    form.add_error(None,"Предыдущий поиск ещё не завершён.")
                else:
                    try:
                        raw,_=sample(form.cleaned_data)
                        ref=form.cleaned_data["reference"]
                        job=enqueue("visual.search",{"actor":str(request.user.pk),"upload":base64.b64encode(raw).decode(),
                                    "threshold":form.cleaned_data["threshold"],"reference_id":ref.pk if ref else None},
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
    return render(request,"records/visual_references.html",{"tab":tab,"refs":Paginator(refs,50).get_page(request.GET.get("page")),
        "form":form,"edit_row":edit_row,"job":job,"can_edit":can_edit,"admin":admin,"error":error,
        "options":options,"settings_form":settings_form,"model":MODEL,"worker_gate":worker_gate,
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
