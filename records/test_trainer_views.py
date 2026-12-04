"""Import HTTP/staging regressions; use only Django's disposable test database."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, RequestFactory, override_settings

from app.trainer_package import write_package
from identity.models import User
from pipeline.models import WorkItem
from records.models import Category, MLModel
from records.trainer_staging import TTL, open_staged


class TrainerImportTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.override = override_settings(MICE_TRAINER_STAGING_DIR=Path(self.tmp.name) / 'staging')
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.user = User.objects.create_superuser('import-test', 'safe-test-password')
        self.client.force_login(self.user)
        session = self.client.session
        session['mice_access_version'] = self.user.access_version
        session.save()
        for key in ('a', 'b'):
            Category.objects.create(pk=key, name=key, mode='custom')
        self.package = Path(self.tmp.name) / 'package.zip'
        meta = dict(engine='tfidf', category_id=None, categories=['a', 'b'],
                    metrics={'labels': ['a', 'b'], 'thresholds': [.4, .6]},
                    thresholds=[.4, .6], eligible=False, versions={})
        write_package(self.package, [(meta, b'not-deserialized-on-web')], {})

    def preview(self):
        return self.client.post('/models/import/', {
            'package': SimpleUploadedFile('package.zip', self.package.read_bytes())},
            HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')

    def test_preview_confirmation_without_reupload(self):
        response = self.preview()
        self.assertContains(response, 'hx-select="unset"')
        self.assertContains(response, 'hx-swap="innerHTML"')
        self.assertNotContains(response, 'type="file"')
        self.assertEqual(MLModel.objects.count(), 0)
        state = self.client.session['trainer_preview']
        response = self.client.post('/models/import/', {'action': 'import',
            'models': ['m1'], 'preview_token': state['token']},
            HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
        self.assertContains(response, 'Процесс импорта модели')
        self.assertEqual(WorkItem.objects.get().kind, 'models.import')
        self.assertFalse((Path(self.tmp.name) / 'staging' / state['token']).exists())
        self.assertNotIn('trainer_preview', self.client.session)

    def submit_package(self):
        self.assertEqual(self.preview().status_code, 200)
        token = self.client.session['trainer_preview']['token']
        response = self.client.post('/models/import/', {'action': 'import',
            'models': ['m1'], 'preview_token': token},
            HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
        self.assertEqual(response.status_code, 200, response.content)
        return WorkItem.objects.get(pk=self.client.session['trainer_import_job'])

    def finish_import(self, job):
        from pipeline.services import claim
        from records.trainer_views import run_import
        predictions = [{'category': 'a', 'threshold': .4}, {'category': 'b', 'threshold': .6}]
        with patch('records.trainer_import.check_versions'), \
             patch('records.trainer_import.infer_models', return_value=(predictions, [])):
            run_import(claim(job.pk, 'reimport-test'))
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')

    def test_import_delete_and_reimport_same_zip(self):
        from records.model_management import model_action
        first = self.submit_package()
        self.finish_import(first)
        model = MLModel.objects.get()
        model_action(self.user, model.pk, 'delete')
        self.assertFalse(MLModel.objects.exists())
        second = self.submit_package()
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(second.status, 'PENDING')
        self.finish_import(second)
        self.assertEqual(MLModel.objects.count(), 1)
        self.assertNotEqual(MLModel.objects.get().pk, model.pk)
        self.assertFalse(MLModel.objects.get().active)

    def test_active_job_reused_and_existing_model_not_duplicated(self):
        first = self.submit_package()
        self.assertEqual(self.submit_package().pk, first.pk)
        self.assertEqual(WorkItem.objects.count(), 1)
        self.finish_import(first)
        original = MLModel.objects.get().pk
        second = self.submit_package()
        self.assertNotEqual(first.pk, second.pk)
        self.finish_import(second)
        self.assertEqual(MLModel.objects.get().pk, original)

    def test_other_admin_cannot_queue_same_package_in_parallel(self):
        job = self.submit_package()
        job.payload = dict(job.payload, actor='another-admin')
        job.save()
        self.assertEqual(self.preview().status_code, 200)
        token = self.client.session['trainer_preview']['token']
        response = self.client.post('/models/import/', {'action': 'import',
            'models': ['m1'], 'preview_token': token})
        self.assertContains(response, 'Этот пакет уже импортируется', status_code=400)
        self.assertEqual(WorkItem.objects.count(), 1)

    def test_staging_rejects_other_user_expiry_and_tampering(self):
        self.preview()
        state = self.client.session['trainer_preview']
        for actor, token in [('other', state['token']), (self.user.pk, 'wrong')]:
            with self.assertRaises(ValueError):
                open_staged(state, actor, token)
        with patch('records.trainer_staging.time.time', return_value=state['created'] + TTL + 1):
            with self.assertRaises(ValueError):
                open_staged(state, self.user.pk, state['token'])
        (Path(self.tmp.name) / 'staging' / state['token']).write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            open_staged(state, self.user.pk, state['token'])

    def test_invalid_selection_preserves_confirmation_and_no_job(self):
        self.preview()
        state = self.client.session['trainer_preview']
        response = self.client.post('/models/import/', {'action': 'import', 'models': ['unknown'],
            'preview_token': state['token']}, HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
        self.assertContains(response, 'Select valid models', status_code=400)
        self.assertContains(response, 'name="preview_token"', status_code=400)
        self.assertFalse(WorkItem.objects.exists())

    def test_navigation_has_target_wrapper(self):
        response = self.client.get('/models/import/', HTTP_HX_REQUEST='true', HTTP_HX_TARGET='mice-content')
        self.assertContains(response, 'id="mice-content"')
        self.assertContains(response, 'id="trainer-import"')
        self.assertNotContains(response, 'результат — в Операциях')

    def test_status_polling_terminal_error_and_permissions(self):
        job = WorkItem.objects.create(kind='models.import', queue='neural',
            deduplication_key='import-status', payload={'actor': self.user.pk})
        url = f'/models/import/{job.pk}/status/'
        response = self.client.get(url)
        self.assertContains(response, 'every 2s')
        self.assertContains(response, 'ожидание в очереди')
        job.status = 'RUNNING'
        job.error = 'ValueError'
        job.output = {'error_detail': 'Старая ошибка'}
        job.save()
        response = self.client.get(url)
        self.assertContains(response, 'выполняется')
        self.assertNotContains(response, 'Старая ошибка')
        self.assertNotContains(response, 'Предыдущая попытка')
        self.assertNotContains(response, 'Ожидается повтор')
        job.status = 'DEAD'
        job.output = {'error_detail': 'NumPy: требуется 2.5.5, установлена 2.4.6 <unsafe>'}
        job.save()
        response = self.client.get(url)
        self.assertContains(response, 'требуется 2.5.5')
        self.assertContains(response, '&lt;unsafe&gt;')
        self.assertNotContains(response, 'every 2s')
        job.status = 'DONE'
        job.output = {'warnings': ['NumPy: допустимое различие версий']}
        job.save()
        response = self.client.get(url)
        self.assertContains(response, 'Перейти к списку моделей')
        self.assertContains(response, 'допустимое различие')
        other = User.objects.create_superuser('other-import-admin', 'safe-test-password')
        job.payload = {'actor': other.pk}
        job.save()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_compatibility_failure_is_logged_and_terminal_after_one_attempt(self):
        from app.trainer_package import PackageCompatibilityError
        from pipeline.tasks import execute
        job = WorkItem.objects.create(kind='models.import', queue='neural',
            deduplication_key='import-failure', payload={'actor': self.user.pk})
        with patch.dict('pipeline.tasks.handlers', {'models.import': ('neural',
                lambda job: (_ for _ in ()).throw(PackageCompatibilityError(
                    'numpy: требуется 2.5.5, установлена 2.4.6')))}):
            with self.assertLogs('pipeline.tasks', level='ERROR') as logs:
                execute.run(str(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, 'DEAD')
        self.assertEqual(job.attempts, 1)
        self.assertIn('требуется 2.5.5', job.output['error_detail'])
        self.assertIn(str(job.pk), logs.output[0])
        self.assertIn('требуется 2.5.5', job.runs.get().error)


class TrainerImportConcurrencyTests(TransactionTestCase):
    setUp = TrainerImportTests.setUp

    def test_simultaneous_confirmations_create_one_job(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import close_old_connections
        from records.trainer_staging import stage
        from records.trainer_views import trainer_import

        states = [stage(SimpleUploadedFile('package.zip', self.package.read_bytes()), self.user.pk)
                  for _ in range(2)]
        barrier = Barrier(2)

        def confirm(state):
            close_old_connections()
            try:
                actor = User.objects.get(pk=self.user.pk)
                request = RequestFactory().post('/models/import/', {'action': 'import',
                    'models': ['m1'], 'preview_token': state['token']},
                    HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
                request.user = actor
                request.session = {'trainer_preview': state}
                barrier.wait(timeout=10)
                response = trainer_import(request)
                return response.status_code, request.session.get('trainer_import_job')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(confirm, states))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(WorkItem.objects.filter(kind='models.import').count(), 1)