"""Two-step package import with session-bound temporary package staging."""
import hashlib
import io

from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from app.trainer_package import MAX_TOTAL
from records.operations import admin_access
from records.trainer_import import import_models, preview


@require_http_methods(["GET", "POST"])
def trainer_import(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    context = {}
    status = 200
    if request.method == "POST":
        try:
            from records.trainer_staging import discard, open_staged, stage

            if request.POST.get("action") == "import":
                state = request.session.get("trainer_preview")
                token = request.POST.get('preview_token', '')
                with open_staged(state, request.user.pk, token) as uploaded:
                    manifest = preview(uploaded, check_runtime=False)
                    context.update(manifest=manifest, preview_token=token)
                    if request.POST.get("trust") != "yes":
                        raise ValueError("Требуется явное подтверждение доверия")
                    available = {m['id'] for m in manifest['models']}
                    selected = available if request.POST.get("all") == "yes" else set(request.POST.getlist("models"))
                    if not selected or selected - available:
                        raise ValueError('Select valid models')
                    from django.db import transaction
                    from pipeline.services import enqueue
                    from records.models import Audit, InferenceArtifact

                    uploaded.seek(0)
                    raw = uploaded.read(MAX_TOTAL + 1)
                    checksum = state['sha256']
                    with transaction.atomic():
                        InferenceArtifact.objects.get_or_create(pk=checksum, defaults={'data': raw})
                        job = enqueue('models.import', {'sha256': checksum, 'selected': sorted(selected),
                            'actor': request.user.pk}, 'model-import:' + checksum + ':' + str(request.user.pk))
                        Audit.objects.create(actor=request.user.pk, action='model_import_requested', target=str(job.pk),
                                             details={'sha256': checksum, 'models': sorted(selected)})
                discard(state)
                request.session.pop("trainer_preview", None)
                context = {'success': f'Импорт поставлен в штатную neural-очередь: {job.pk}. Результат — в Операциях; модели появятся неактивными после CPU-проверки.'}
            else:
                uploaded = request.FILES.get("package")
                if not uploaded or uploaded.size > MAX_TOTAL:
                    raise ValueError("Выберите ZIP допустимого размера (до 2 ГиБ)")
                manifest = preview(uploaded, check_runtime=False)
                uploaded.seek(0)
                discard(request.session.pop('trainer_preview', None))
                state = stage(uploaded, request.user.pk)
                request.session['trainer_preview'] = state
                context.update(manifest=manifest, preview_token=state['token'])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            context["error"] = str(exc)
            status = 400
    # Boosted navigation expects the full #mice-content wrapper. Only an
    # explicit POST from the import form may return the inner fragment.
    partial_post = (request.method == "POST" and request.headers.get("HX-Request") == "true"
                    and request.headers.get("HX-Target") == "trainer-import")
    template = "records/trainer_import_content.html" if partial_post else "records/trainer_import.html"
    return render(request, template, context, status=status)


def run_import(job):
    """Idempotent fenced model import on the existing neural worker, never web."""
    from django.db import transaction

    from pipeline.services import finish, locked_current
    from records.models import Audit, InferenceArtifact
    row = InferenceArtifact.objects.get(pk=job.payload['sha256'])
    raw = bytes(row.data)
    if hashlib.sha256(raw).hexdigest() != job.payload['sha256']:
        raise ValueError('Import snapshot checksum mismatch')
    from identity.models import User
    actor = User.objects.get(pk=job.payload['actor'])
    if not actor.is_active or not actor.has_perm('identity.administer'):
        raise ValueError('Import authorization was revoked')
    # Fence the trusted import and its writes together. One local operator job,
    # not mail-path inference; rollback on failure leaves no partial model rows.
    with transaction.atomic():
        locked_current(job.pk, job.token)
        imported = import_models(io.BytesIO(raw), job.payload['selected'], trusted=True, commit=True)
        Audit.objects.create(actor=job.payload['actor'], action='models_imported', target=str(job.pk),
                             details={'sha256': job.payload['sha256'], 'model_ids': [m.pk for m in imported]})
        finish(job.pk, job.token, {'model_ids': [m.pk for m in imported], 'active': False})