"""Import HTTP/staging regressions; use only Django's disposable test database."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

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
        response = self.client.post('/models/import/', {'action': 'import', 'trust': 'yes',
            'models': ['m1'], 'preview_token': state['token']},
            HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
        self.assertContains(response, 'neural-очередь')
        self.assertEqual(WorkItem.objects.get().kind, 'models.import')
        self.assertFalse((Path(self.tmp.name) / 'staging' / state['token']).exists())
        self.assertNotIn('trainer_preview', self.client.session)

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

    def test_missing_trust_preserves_confirmation_and_no_job(self):
        self.preview()
        state = self.client.session['trainer_preview']
        response = self.client.post('/models/import/', {'action': 'import', 'models': ['m1'],
            'preview_token': state['token']}, HTTP_HX_REQUEST='true', HTTP_HX_TARGET='trainer-import')
        self.assertContains(response, 'Требуется явное подтверждение', status_code=400)
        self.assertContains(response, 'name="preview_token"', status_code=400)
        self.assertFalse(WorkItem.objects.exists())

    def test_navigation_has_target_wrapper(self):
        response = self.client.get('/models/import/', HTTP_HX_REQUEST='true', HTTP_HX_TARGET='mice-content')
        self.assertContains(response, 'id="mice-content"')
        self.assertContains(response, 'id="trainer-import"')