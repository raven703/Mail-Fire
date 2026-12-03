"""Host-side production transfer contracts; no Docker daemon required."""
import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import deployment_bundle as bundle


class ProductionTransferTests(unittest.TestCase):
    def test_external_local_volumes_are_recreated_without_source_data(self):
        config = {'volumes': {'postgres': {'name': 'mice_postgres', 'external': True}}}
        with patch.object(bundle, 'inspect', return_value={'Driver': 'local', 'Options': None}):
            bundle.portable_volumes(config)
        self.assertEqual(config['volumes']['postgres'], {'name': '${COMPOSE_PROJECT_NAME}_postgres'})

    def test_nonstandard_external_volume_is_rejected(self):
        config = {'volumes': {'postgres': {'name': 'mice_postgres', 'external': True}}}
        with patch.object(bundle, 'inspect', return_value={'Driver': 'local', 'Options': {'device': '/data'}}):
            with self.assertRaisesRegex(ValueError, 'nonstandard volume'):
                bundle.portable_volumes(config)

    def test_project_network_collision_is_rejected(self):
        config = {'networks': {'default': {'name': 'production_default'}}}
        with patch.object(bundle, 'capture', side_effect=['', '', '', 'production_default\n']):
            with self.assertRaisesRegex(ValueError, 'network already exists'):
                bundle.require_empty_project('production', config)

    def test_verify_rejects_tampered_install_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            script = directory / 'install.sh'
            script.write_text('original')
            (directory / 'checksums.json').write_text(json.dumps({'install.sh': bundle.digest(script)}))
            script.write_text('tampered')
            with self.assertRaisesRegex(ValueError, 'Checksum mismatch'):
                bundle.verify(directory)

    def test_running_image_id_must_match_local_tag(self):
        config = {'services': {'web': {'image': 'mice-runtime:current'}}}
        container = {'Config': {'Labels': {'com.docker.compose.service': 'web'}},
                     'Image': 'sha256:old'}
        with patch.object(bundle, 'inspect', return_value={
            'Id': 'sha256:current', 'Config': {'Labels': {'org.opencontainers.image.revision': 'a' * 40}}
        }):
            with self.assertRaisesRegex(ValueError, 'differs from Compose'):
                bundle.checked_images(config, [container])
            container['Image'] = 'sha256:current'
            images, revisions = bundle.checked_images(config, [container])
        self.assertEqual(images, {'mice-runtime:current': 'sha256:current'})
        self.assertEqual(revisions['mice-runtime:current'], 'a' * 40)

    def test_copy_asset_refuses_external_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = root / 'model'
            model.mkdir()
            (root / 'outside').write_text('external')
            (model / 'weights').symlink_to('../outside')
            with self.assertRaisesRegex(ValueError, 'external/absolute symlink'):
                bundle.copy_asset(model, root / 'destination')

    def test_install_checks_destination_before_loading_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'deployment.json').write_text(json.dumps({
                'includes_images': True, 'images': {'mice-runtime:current': 'sha256:current'}
            }))
            args = argparse.Namespace(directory=tmp, project='mice', set=[])
            with patch.object(bundle.os, 'geteuid', return_value=0), \
                 patch.object(bundle, 'verify'), \
                 patch.object(bundle, 'capture', return_value='{}'), \
                 patch.object(bundle, 'require_empty_project', side_effect=ValueError('Destination occupied')), \
                 patch.object(bundle, 'run') as command, \
                 patch.object(bundle, 'install') as install:
                with self.assertRaisesRegex(ValueError, 'Destination occupied'):
                    bundle.install_production(args)
                command.assert_not_called()
                install.assert_not_called()

    def test_install_orders_prepare_load_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'deployment.json').write_text(json.dumps({
                'includes_images': True, 'images': {'mice-runtime:current': 'sha256:current'}
            }))
            args = argparse.Namespace(directory=tmp, project='mice', set=[])
            actions = []
            with patch.object(bundle.os, 'geteuid', return_value=0), \
                 patch.object(bundle, 'verify'), \
                 patch.object(bundle, 'capture', side_effect=['{}', '']), \
                 patch.object(bundle, 'require_empty_project'), \
                 patch.object(bundle, 'install', side_effect=lambda a: actions.append('prepare' if a.prepare else 'restore')), \
                 patch.object(bundle, 'run', side_effect=lambda a: actions.append(a)):
                bundle.install_production(args)
            self.assertEqual(actions, ['prepare', ['docker', 'load', '-i', directory / 'images.tar'], 'restore'])


if __name__ == '__main__':
    unittest.main()
