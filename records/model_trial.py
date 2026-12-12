"""Manual read-only model probes on the existing neural.infer queue."""
from types import SimpleNamespace
from uuid import uuid4

from django import forms
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.models import MLModel, Message, Attachment
from records.operations import admin_access
from records.workspace import access


class TrialForm(forms.Form):
    text = forms.CharField(required=False, strip=False, max_length=250000,
                           widget=forms.Textarea, label='Точный входной текст')
    message = forms.ModelChoiceField(queryset=Message.objects.none(), required=False,
                                    label='Или сохранённое письмо (последние 100)')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        recent = Message.objects.filter(status__in=['ANALYZED', 'PARTIAL'], content__isnull=False
            ).order_by('-created_at', '-pk').values('pk')[:100]
        self.fields['message'].queryset = Message.objects.filter(pk__in=recent).order_by('-created_at', '-pk')

    def clean(self):
        data = super().clean()
        if not self.errors and bool(data.get('text')) == bool(data.get('message')):
            raise forms.ValidationError('Введите текст или выберите одно письмо.')
        return data


@require_http_methods(['GET', 'POST'])
def page(request, model_id):
    denied = admin_access(request) or access(request, originals=True)
    if denied is not None:
        return denied
    model = get_object_or_404(MLModel.objects.defer('artifact'), pk=model_id)
    form = TrialForm(request.POST if request.method == 'POST' else None)
    job = None
    if request.method == 'POST' and form.is_valid():
        job = enqueue('neural.infer', {'model_trial': True, 'owner': str(request.user.pk),
            'model_id': model.pk, 'sha256': model.artifact_sha256,
            'message_id': form.cleaned_data['message'].pk if form.cleaned_data['message'] else None,
            'text': form.cleaned_data['text']}, 'model-trial:' + uuid4().hex, max_attempts=1)
        return redirect(reverse('model-trial', args=[model.pk]) + '?job=' + str(job.pk))
    if request.GET.get('job'):
        job = get_object_or_404(WorkItem, pk=request.GET['job'], kind='neural.infer',
            payload__model_trial=True, payload__owner=str(request.user.pk), payload__model_id=model.pk)
    return render(request, 'records/model_trial.html', {'model': model, 'form': form, 'job': job})


def run(job):
    from identity.models import User
    from app.ml_runtime import infer_models
    from app.model_cache import ArtifactRef
    from policy_engine.evidence_presentation import span_parts

    actor = User.objects.get(pk=job.payload['owner'])
    if not actor.is_active or not all(actor.has_perm(p) for p in ('identity.administer', 'identity.view_originals')):
        raise ValueError('Trial authorization revoked')
    model = MLModel.objects.defer('artifact').get(pk=job.payload['model_id'])
    if model.artifact_sha256 != job.payload['sha256']:
        raise ValueError('Trial model changed')
    sources = [('text', '', job.payload['text'])]
    if job.payload.get('message_id'):
        message = Message.objects.select_related('content').get(pk=job.payload['message_id'])
        if not message.content_id:
            raise ValueError('Message content unavailable')
        length = message.content.analysis.get('semantic_body_length')
        if type(length) is not int or not 0 <= length <= len(message.content.text):
            raise ValueError('Verified body boundary unavailable')
        sources = [('subject', '', message.subject), ('body', '', message.content.text[:length])]
        sources.extend((a.pk, a.name, a.text) for a in Attachment.objects.filter(message=message).order_by('pk'))
    probe = SimpleNamespace(id=model.pk, engine=model.engine, category_id=model.category_id,
        metrics=model.metrics, active=True, eligible=False,
        artifact=ArtifactRef(model.artifact_sha256, model.artifact_size))
    results = []
    # Bounded manual probe, no message/content/policy/incident/notification writes.
    if len(sources) > 32:
        raise ValueError('Incomplete trial: too many documents')
    for identifier, filename, text in sources:
        predictions, errors = infer_models([probe], text, experimental=True)
        results.append({'document_id': identifier, 'filename': filename, 'predictions': predictions,
            'errors': errors, 'parts': span_parts(text, predictions[0].get('threat_spans', [])) if predictions else [],
            'skipped': not text.strip()})
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        current.payload = {k: v for k, v in current.payload.items() if k != 'text'}
        current.save(update_fields=['payload'])
        finish(job.pk, job.token, {'experimental': True, 'results': results, 'policies_executed': False})