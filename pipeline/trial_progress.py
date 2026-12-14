"""Durable, fenced execution observations for the existing category trial."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps

from django.db import transaction
from django.utils import timezone

from pipeline.services import locked_current

_observer = ContextVar('category_trial_observer', default=None)
LABELS = {'waiting': 'Ожидание', 'queued': 'В очереди', 'running': 'Выполняется',
          'done': 'Завершено', 'skipped': 'Пропущено', 'error': 'Ошибка', 'timeout': 'Таймаут'}


def observed_call(name, kind, function, *args, **kwargs):
    observer = _observer.get()
    if observer is None:
        return function(*args, **kwargs)
    return observer.call(name, kind, function, *args, **kwargs)


def observed_scope(name, kind, **metadata):
    observer = _observer.get()
    return observer.stage(name, kind, **metadata) if observer else nullcontext()


def observed_result(**metadata):
    observer = _observer.get()
    if observer and observer.parent is not None:
        observer.events[observer.parent].update(metadata)
        observer.save()


class Recorder:
    def __init__(self, job):
        self.job = job
        self.events = list((job.output or {}).get('execution', []))
        self.parent = None

    def save(self):
        with transaction.atomic():
            from pipeline.models import WorkItem
            current = WorkItem.objects.select_for_update().get(pk=self.job.pk)
            if current.status != 'DONE' or current.token != self.job.token:
                current = locked_current(self.job.pk, self.job.token)
            current.output = {**current.output, 'execution': self.events}
            current.save(update_fields=['output'])

    @contextmanager
    def stage(self, name, kind, **metadata):
        now = timezone.now()
        event = {'id': len(self.events), 'parent': self.parent, 'name': str(name), 'kind': kind,
                 'status': 'running', 'started_at': now.isoformat(),
                 'wait_ms': max(0, round((now - self.job.created_at).total_seconds() * 1000, 2)),
                 'queue_ms': max(0, round(((self.job.started_at or now) - self.job.created_at).total_seconds() * 1000, 2)),
                 **metadata}
        self.events.append(event)
        self.save()
        previous, self.parent = self.parent, event['id']
        try:
            yield event
        except Exception as exc:
            event.update(status='timeout' if isinstance(exc, TimeoutError) else 'error',
                         reason=f'{type(exc).__name__}: {exc}'[:500], result='Неопределённый результат')
            raise
        else:
            if event['status'] == 'running':
                event['status'] = 'done'
        finally:
            self.parent = previous
            event['duration_ms'] = round((timezone.now() - now).total_seconds() * 1000, 2)
            event['finished_at'] = timezone.now().isoformat()
            self.save()

    def call(self, name, kind, function, *args, **kwargs):
        parent = self.events[self.parent] if self.parent is not None else {}
        rule_id = getattr(args[0], 'id', None) if args else None
        role = ('Ведущий' if rule_id and rule_id == parent.get('leader') else
                'Подтверждающий' if rule_id and rule_id == parent.get('supporter') else kind)
        if rule_id:
            for bucket in self.job.payload.get('configuration', {}).get('groups', []):
                from app.rule_groups import effective_groups
                for group in effective_groups(bucket['category'], bucket['rules']):
                    if rule_id == group.get('leader'):
                        role = 'Ведущий'
                    elif rule_id == group.get('supporter'):
                        role = 'Подтверждающий'
        with self.stage(name, kind, role=role, rule_id=rule_id) as event:
            result = function(*args, **kwargs)
            if isinstance(result, dict):
                event.update(score=result.get('confidence'), threshold=result.get('threshold'),
                             fragments=result.get('threat_spans', result.get('fragments', [])))
                rule = args[0] if args and hasattr(args[0], 'config') else None
                if rule is not None and kind == 'ml' and event['score'] is not None:
                    from app.ml_thresholds import effective_threshold
                    event['threshold'], event['threshold_source'] = effective_threshold(rule.config, result)
                matched = result.get('matched')
                if event['score'] is not None and event['threshold'] is not None:
                    matched = event['score'] >= event['threshold']
                if result.get('coverage') == 'incomplete':
                    matched = None
                    event['reason_code'] = result.get('reason_code', '')
                    event['reason'] = result.get('error', '')
                if result.get('dual_threshold'):
                    event['dual_threshold'] = result['dual_threshold']
                event['result'] = 'Сработал' if matched else 'Не сработал' if matched is False else 'Неопределённый результат'
            elif isinstance(result, list):
                matched = any(item.get('matched', True) for item in result)
                event.update(result='Сработал' if matched else 'Не сработал', fragments=result)
            elif isinstance(result, tuple) and len(result) == 2:
                predictions, errors = result
                event.update(result='Неопределённый результат' if errors else 'Сработал' if predictions else 'Не сработал')
                if errors:
                    event.update(status='error', reason=str(errors)[:500])
            elif result is None:
                event.update(status='skipped', reason='Нет доступного результата; подробности в диагностике группы',
                             result='Неопределённый результат')
        return result


def trial_execution(name, kind):
    """Instrument only trial jobs; production execution remains unchanged."""
    def decorate(function):
        @wraps(function)
        def wrapped(job, *args, **kwargs):
            if not job.payload.get('trial'):
                return function(job, *args, **kwargs)
            recorder = Recorder(job)
            token = _observer.set(recorder)
            try:
                with recorder.stage(name, kind):
                    return function(job, *args, **kwargs)
            finally:
                _observer.reset(token)
        return wrapped
    return decorate


def execution_view(job):
    """Project persisted events and the frozen route, never invent progress."""
    from app.rule_groups import effective_groups
    now = timezone.now()
    expired = job.status == 'RUNNING' and job.deadline is not None and job.deadline <= now
    terminal = job.status not in {'PENDING', 'RUNNING'} or expired
    events = [dict(event) for event in job.output.get('execution', [])]
    by_id = {}
    roots = []
    for event in events:
        event['children'] = []
        if event['status'] == 'running' and terminal:
            event.update(status='timeout' if expired else 'error',
                         reason=job.error or 'Worker завершился без события окончания', result='Неопределённый результат')
        event['status_label'] = LABELS.get(event['status'], event['status'])
        by_id[event['id']] = event
        parent = by_id.get(event.get('parent'))
        (parent['children'] if parent else roots).append(event)
    route = []
    def state(name, rule_id=None):
        matching = [event for event in events if (event.get('rule_id') == rule_id if rule_id else event['name'] == str(name))]
        status = ('running' if any(e['status'] == 'running' for e in matching) else
                  matching[-1]['status'] if matching else 'skipped' if terminal else 'queued' if job.status == 'PENDING' else 'waiting')
        return LABELS.get(status, status)
    for bucket in job.payload.get('configuration', {}).get('groups', []):
        category = {'name': bucket['category']['name'], 'status': state(bucket['category']['name']), 'groups': []}
        rules = {rule['id']: rule for rule in bucket['rules']}
        for group in effective_groups(bucket['category'], bucket['rules']):
            members = []
            for key in group['rules']:
                rule = rules.get(key)
                if rule:
                    role = 'Ведущий' if key == group.get('leader') else 'Подтверждающий' if key == group.get('supporter') else rule['kind']
                    members.append({'name': rule.get('title', key), 'role': role, 'status': state(rule.get('title', key), key),
                                    'model': rule.get('config', {}).get('model_sha256', '')})
            category['groups'].append({'name': group['title'], 'status': state(group['title']), 'rules': members})
        route.append(category)
    previous = job.payload.get('previous_trial_job')
    if previous:
        from pipeline.models import WorkItem
        prior = WorkItem.objects.filter(pk=previous, payload__trial__owner=job.payload['trial']['owner']).first()
        if prior:
            roots = execution_view(prior)['events'] + roots
    return {'events': roots, 'route': route, 'poll': not terminal,
            'status': 'timeout' if expired else 'queued' if job.status == 'PENDING' else
                      'running' if job.status == 'RUNNING' else 'done' if job.status == 'DONE' else 'error'}