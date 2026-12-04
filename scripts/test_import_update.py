"""Focused offline updater checks without Docker or deployment changes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts import deployment_bundle


with patch.dict(sys.modules, {'deployment_bundle': deployment_bundle}):
    spec = importlib.util.spec_from_file_location(
        'import_updater', Path(__file__).with_name('apply_import_update.py'))
    updater = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(updater)


class ImportUpdateTests(unittest.TestCase):
    def setUp(self):
        self.metadata = {'revision': 'revision',
                         'services': {'web': 'runtime:revision', 'neural': 'neural:revision'},
                         'images': {'runtime:revision': 'sha256:source'}}

    def test_different_image_id_is_accepted_and_all_service_tags_checked(self):
        image = {'Id': 'sha256:destination', 'Config': {'Labels': {
            'org.opencontainers.image.revision': 'revision'}}}
        with patch.object(updater.subprocess, 'check_output', return_value=json.dumps([image])) as inspect:
            updater.verify_images(self.metadata)
        self.assertEqual([call.args[0][-1] for call in inspect.call_args_list],
                         ['runtime:revision', 'neural:revision'])

    def test_wrong_or_missing_revision_rejected(self):
        for labels in ({'org.opencontainers.image.revision': 'other'}, {}, None):
            with self.subTest(labels=labels), patch.object(updater.subprocess, 'check_output',
                    return_value=json.dumps([{'Config': {'Labels': labels}}])):
                with self.assertRaisesRegex(ValueError, 'Wrong image revision'):
                    updater.verify_images(self.metadata)

    def test_missing_tag_rejected(self):
        with patch.object(updater.subprocess, 'check_output',
                side_effect=subprocess.CalledProcessError(1, ['docker', 'image', 'inspect'])):
            with self.assertRaises(subprocess.CalledProcessError):
                updater.verify_images(self.metadata)

    def test_load_failure_is_not_ignored(self):
        with patch.object(updater.subprocess, 'run',
                side_effect=subprocess.CalledProcessError(1, ['docker', 'load'])) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                updater.run(['docker', 'load', '-i', 'images.tar'])
        self.assertEqual(run.call_args.args[0], ['docker', 'load', '-i', 'images.tar'])
        self.assertTrue(run.call_args.kwargs['check'])
        self.assertEqual(run.call_args.kwargs['env']['COMPOSE_PARALLEL_LIMIT'], '1')

    def test_revision_settings_preserve_unrelated_environment(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '.env'
            path.write_text('SECRET=keep\nMICE_IMAGE_REVISION=base\nMICE_RUNTIME_REVISION=old\n')
            changes = updater.revision_changes({'web': 'mice-runtime:new',
                'frontend': 'mice-nginx:new', 'neural': 'mice-neural:new'})
            updater.update_env(path, changes)
            value = path.read_text()
            self.assertIn('SECRET=keep', value)
            self.assertIn('MICE_IMAGE_REVISION=base', value)
            for name in ('RUNTIME', 'NGINX', 'NEURAL'):
                self.assertIn('MICE_' + name + "_REVISION='new'", value)

    def test_running_container_must_have_target_tag_and_revision(self):
        row = {'Config': {'Image': 'runtime:revision', 'Labels': {
            'com.docker.compose.service': 'web', 'org.opencontainers.image.revision': 'revision'}},
            'State': {'Running': True, 'Health': {'Status': 'healthy'}}}
        def verify():
            with patch.object(updater.subprocess, 'check_output', side_effect=['container', json.dumps([row])]):
                updater.verify_running(['docker', 'compose'], {'web': 'runtime:revision'}, 'revision')
        verify()
        row['Config']['Labels']['org.opencontainers.image.revision'] = 'old'
        with self.assertRaisesRegex(ValueError, 'verification failed'):
            verify()
        row['Config']['Labels']['org.opencontainers.image.revision'] = 'revision'
        row['Config']['Image'] = 'runtime:old'
        with self.assertRaisesRegex(ValueError, 'verification failed'):
            verify()


if __name__ == '__main__':
    unittest.main()