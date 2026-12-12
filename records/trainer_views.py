"""Two-step package import with session-bound temporary package staging."""
import hashlib
import io
import warnings
import logging
import uuid

from django.shortcuts import render, get_object_or_404
from django.views.decorators.http import require_http_methods

from app.trainer_package import MAX_TOTAL
from records.operations import admin_access
from records.trainer_import import import_models, preview

logger = logging.getLogger(__name__)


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
                    available = {m['id'] for m in manifest['models']}
                    if set(request.POST.getlist('models')) - available:
                        raise ValueError('Select valid models')
                    selected = available if len(available) == 1 or request.POST.get("all") == "yes" else set(request.POST.getlist("models"))
                    if not selected or selected - available:
                        raise ValueError('Select valid models')
                    from django.db import transaction
                    from pipeline.services import enqueue
                    from records.models import Audit, InferenceArtifact
                    from pipeline.models import WorkItem

                    uploaded.seek(0)
                    raw = uploaded.read(MAX_TOTAL + 1)
                    checksum = state['sha256']
                    with transaction.atomic():
                        InferenceArtifact.objects.get_or_create(pk=checksum, defaults={'data': raw})
                        # Serialize requests for this package, including the first
                        # request from another administrator/session. Terminal jobs
                        # are history, not proof that their model rows still exist.
                        InferenceArtifact.objects.select_for_update().get(pk=checksum)
                        payload = {'sha256': checksum, 'selected': sorted(selected), 'actor': request.user.pk}
                        if WorkItem.objects.filter(kind='models.import', status__in=['PENDING', 'RUNNING'],
                                payload__sha256=checksum).exclude(payload=payload).exists():
                            raise ValueError('Этот пакет уже импортируется. Дождитесь завершения текущего задания.')
                        job = WorkItem.objects.filter(kind='models.import',
                            status__in=['PENDING', 'RUNNING'], payload=payload).order_by('created_at').first()
                        if job is None:
                            job = enqueue('models.import', payload, 'model-import:' + str(uuid.uuid4()))
                        Audit.objects.create(actor=request.user.pk, action='model_import_requested', target=str(job.pk),
                                             details={'sha256': checksum, 'models': sorted(selected)})
                discard(state)
                request.session.pop("trainer_preview", None)
                request.session['trainer_import_job'] = str(job.pk)
                context = {'job': job}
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
    if request.method == 'GET' and request.session.get('trainer_import_job'):
        from pipeline.models import WorkItem
        context['job'] = WorkItem.objects.filter(pk=request.session['trainer_import_job'],
            kind='models.import', payload__actor=request.user.pk).first()
    # Boosted navigation expects the full #mice-content wrapper. Only an
    # explicit POST from the import form may return the inner fragment.
    partial_post = (request.method == "POST" and request.headers.get("HX-Request") == "true"
                    and request.headers.get("HX-Target") == "trainer-import")
    template = "records/trainer_import_content.html" if partial_post else "records/trainer_import.html"
    return render(request, template, context, status=status)


@require_http_methods(['GET'])
def trainer_import_status(request, job_id):
    denied = admin_access(request)
    if denied is not None:
        return denied
    from pipeline.models import WorkItem
    job = get_object_or_404(WorkItem, pk=job_id, kind='models.import', payload__actor=request.user.pk)
    return render(request, 'records/trainer_import_status.html', {'job': job})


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
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter('always', UserWarning)
            imported = import_models(io.BytesIO(raw), job.payload['selected'], trusted=True, commit=True,
                                     idempotent=True)
        notices = sorted({str(item.message) for item in captured if 'NumPy:' in str(item.message)})
        for notice in notices:
            logger.warning('Model import compatibility warning job=%s: %s', job.pk, notice)
        Audit.objects.create(actor=job.payload['actor'], action='models_imported', target=str(job.pk),
                             details={'sha256': job.payload['sha256'], 'model_ids': [m.pk for m in imported]})
        finish(job.pk, job.token, {'model_ids': [m.pk for m in imported], 'active': False,
                                 'warnings': notices})