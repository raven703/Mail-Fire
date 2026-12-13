from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from pipeline.trial_progress import Recorder, execution_view, observed_call, trial_execution, _observer


class TrialExecutionTests(SimpleTestCase):
    def test_dual_error_remains_unknown_with_saved_trace(self):
        recorder = Recorder(self.job(created_at=timezone.now()))
        trace = {'decision': 'incomplete', 'primary_score': .02, 'checks': [{'error': 'RuntimeError'}]}
        with patch.object(recorder, 'save'):
            recorder.call('2HEAD', 'ml', lambda: {'confidence': .02, 'threshold': .7,
                          'matched': None, 'coverage': 'incomplete', 'dual_threshold': trace})
        self.assertEqual(recorder.events[0]['result'], 'Неопределённый результат')
        self.assertEqual(recorder.events[0]['dual_threshold'], trace)

    def job(self, **overrides):
        return SimpleNamespace(status='RUNNING', deadline=timezone.now() + timedelta(minutes=1), started_at=timezone.now(),
                               payload={'trial': {'owner': 'admin'}}, output={}, error='', **overrides)

    def test_expired_worker_never_remains_running(self):
        job = self.job()
        job.deadline = timezone.now() - timedelta(seconds=1)
        job.output = {'execution': [{'id': 0, 'parent': None, 'name': 'C2', 'status': 'running'}]}
        state = execution_view(job)
        self.assertFalse(state['poll'])
        self.assertEqual(state['events'][0]['status'], 'timeout')
        self.assertEqual(state['status'], 'timeout')

    def test_failed_worker_preserves_finished_steps(self):
        job = self.job()
        job.status, job.error = 'DEAD', 'WorkerLostError'
        job.output = {'execution': [
            {'id': 0, 'parent': None, 'name': 'Done', 'status': 'done'},
            {'id': 1, 'parent': None, 'name': 'C2', 'status': 'running'}]}
        state = execution_view(job)
        self.assertEqual([e['status'] for e in state['events']], ['done', 'error'])
        self.assertIn('WorkerLostError', state['events'][1]['reason'])

    def test_observer_records_real_nested_calls_and_errors(self):
        job = self.job(created_at=timezone.now())
        recorder = Recorder(job)
        token = _observer.set(recorder)
        try:
            with patch.object(recorder, 'save'):
                with recorder.stage('Group', 'group', leader='r'):
                    result = observed_call('C2', 'ml', lambda rule: {
                        'confidence': .9, 'threshold': .2, 'matched': True,
                        'threat_spans': [{'text': '<script>evidence</script>'}]}, SimpleNamespace(id='r'))
                    self.assertTrue(result['matched'])
                    with self.assertRaises(ValueError):
                        observed_call('Bad', 'ml', lambda: (_ for _ in ()).throw(ValueError('bad artifact')))
        finally:
            _observer.reset(token)
        self.assertEqual(recorder.events[1]['parent'], 0)
        self.assertEqual(recorder.events[1]['role'], 'Ведущий')
        self.assertEqual(recorder.events[1]['result'], 'Сработал')
        self.assertEqual(recorder.events[2]['status'], 'error')
        self.assertGreaterEqual(recorder.events[1]['duration_ms'], 0)
        job.output = {'execution': recorder.events}
        node = execution_view(job)['events'][0]
        html = render_to_string('policy_engine/_execution_node.html', {'node': node})
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>evidence', html)

    def test_nontrial_does_not_create_observer_or_change_result(self):
        @trial_execution('Analysis', 'analysis')
        def handler(job):
            return observed_call('Model', 'ml', lambda: 42)
        with patch.object(Recorder, 'save') as save:
            self.assertEqual(handler(SimpleNamespace(payload={})), 42)
        save.assert_not_called()

    def test_display_uses_applied_rule_threshold(self):
        recorder = Recorder(self.job(created_at=timezone.now()))
        token = _observer.set(recorder)
        try:
            with patch.object(recorder, 'save'):
                observed_call('C2', 'ml', lambda rule: {'confidence': .4, 'threshold': .8, 'matched': False},
                              SimpleNamespace(id='r', config={'min_confidence': .3}))
        finally:
            _observer.reset(token)
        self.assertEqual(recorder.events[0]['threshold'], .3)
        self.assertEqual(recorder.events[0]['result'], 'Сработал')


class DurableTrialExecutionTests(TestCase):
    def test_events_survive_finish_and_reload(self):
        from pipeline.services import enqueue, claim, finish
        from pipeline.models import WorkItem

        queued = enqueue('analysis.group_trial', {'trial': {'owner': 'admin'}}, 'execution-test', max_attempts=1)
        job = claim(queued.pk, 'test-worker')

        @trial_execution('Preparation', 'preparation')
        def handler(current):
            observed_call('Detector', 'local', lambda: [])
            finish(current.pk, current.token, {'result': 'complete'})

        handler(job)
        restored = WorkItem.objects.get(pk=job.pk)
        self.assertEqual(restored.status, 'DONE')
        self.assertEqual(restored.output['result'], 'complete')
        self.assertEqual([event['status'] for event in restored.output['execution']], ['done', 'done'])
        self.assertFalse(execution_view(restored)['poll'])