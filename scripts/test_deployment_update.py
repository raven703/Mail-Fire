"""Offline update contracts: temporary files and mocked Docker, no live deployment."""
import copy
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import deployment_update as update


class UpdateTests(unittest.TestCase):
    def identity(self, layer='base'):
        return {'layers': [layer], 'source': layer, 'platform': ['linux', 'amd64', ''],
                'config': {'User': '10001'}, 'revision': 'a' * 40}

    def manifest(self):
        return {'version': 2, 'images': {'runtime:old': self.identity()},
                'services': {'web': 'runtime:old'}, 'files': {'update.sh': 'old'}}

    def test_one_multiple_and_no_image_delta(self):
        baseline = self.manifest()
        target = copy.deepcopy(baseline)
        target['files']['update.sh'] = 'new'
        self.assertEqual(update.plan(baseline, target)['images'], [])
        target['images']['runtime:new'] = self.identity('new')
        target['services']['web'] = 'runtime:new'
        self.assertEqual(update.plan(baseline, target)['images'], ['runtime:new'])
        target['images']['nginx:new'] = self.identity('nginx')
        target['services']['frontend'] = 'nginx:new'
        delta = update.plan(baseline, target)
        self.assertEqual(delta['images'], ['nginx:new', 'runtime:new'])
        self.assertEqual(delta['services'], ['frontend', 'web'])

    def test_cross_engine_identity_does_not_depend_on_image_id_or_tag(self):
        left, right = self.identity(), self.identity()
        left['id'], right['id'] = 'config-id', 'manifest-id'
        self.assertTrue(update.same_image(left, right))
        right['config']['User'] = 'root'
        self.assertFalse(update.same_image(left, right))

    def test_text_merge_preserves_comments_anchors_and_local_settings(self):
        base = '# comment\nx-common: &common\n  read_only: true\nservices:\n  web:\n    <<: *common\n    image: ${WEB}\n    cpus: 1\n'
        local = base.replace('cpus: 1', 'cpus: 0.5')
        incoming = '# updated comment\n' + base.split('\n', 1)[1]
        result = update.merge_compose(base, local, incoming)
        self.assertIn('cpus: 0.5', result)
        self.assertIn('&common', result)
        self.assertIn('*common', result)
        self.assertIn('# updated comment', result)
        with self.assertRaisesRegex(ValueError, 'Конфликт'):
            update.merge_compose(base, local, base.replace('cpus: 1', 'cpus: 2'))

    def test_new_service_and_security_checks(self):
        service = {'read_only': True, 'cap_drop': ['ALL'], 'security_opt': ['no-new-privileges:true'],
                   'mem_limit': 1024, 'cpus': 1, 'volumes': [], 'ports': []}
        old = {'services': {'web': service}}
        new = copy.deepcopy(old)
        new['services']['parser'] = dict(service)
        update.validate_compose(old, new)
        new['services']['parser']['privileged'] = True
        with self.assertRaisesRegex(ValueError, 'безопасности'):
            update.validate_compose(old, new)
        new = copy.deepcopy(old)
        new['services']['web']['mem_limit'] = 2048
        with self.assertRaisesRegex(ValueError, 'ресурсного'):
            update.validate_compose(old, new)

    def test_archive_rejects_traversal_links_duplicates_and_corruption(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for kind in ('traversal', 'link', 'duplicate'):
                archive = root / (kind + '.tar.gz')
                with tarfile.open(str(archive), 'w:gz') as stream:
                    member = tarfile.TarInfo('../outside' if kind == 'traversal' else 'file')
                    if kind == 'link':
                        member.type = tarfile.SYMTYPE
                        member.linkname = '/etc/passwd'
                    stream.addfile(member)
                    if kind == 'duplicate':
                        stream.addfile(member)
                with self.assertRaises(ValueError):
                    update.unpack(archive, root)
            archive.write_bytes(b'broken')
            with self.assertRaises(tarfile.TarError):
                update.unpack(archive, root)

    def test_signature_and_changed_payload(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            private, public = root / 'private.pem', root / 'public.pem'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
                            '-out', str(private)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            stage = root / 'stage'
            stage.mkdir()
            payload = stage / 'files/update.sh'
            payload.parent.mkdir()
            payload.write_text('safe')
            manifest = {'version': 2, 'delta': {'files': ['update.sh'], 'images': [], 'removed_services': []},
                        'checksums': {'files/update.sh': update.bundle.digest(payload)}}
            path = stage / 'update-manifest.json'
            path.write_text(json.dumps(manifest))
            update.sign(path, private, stage / 'update-manifest.sig')
            self.assertEqual(update.verify_package(stage, public), manifest)
            payload.write_text('tampered')
            with self.assertRaisesRegex(ValueError, 'Повреждён'):
                update.verify_package(stage, public)
            path.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'Подпись'):
                update.verify_package(stage, public)

    def test_parallel_update_lock(self):
        with tempfile.TemporaryDirectory() as name:
            with update.update_lock(Path(name)):
                with self.assertRaisesRegex(ValueError, 'Другое обновление'):
                    with update.update_lock(Path(name)):
                        self.fail('lock bypass')

    def test_full_export_writes_block_yaml(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'compose.yaml'
            update.bundle.write_compose_yaml(path, {'services': {'web': {
                'image': 'mice-runtime:${MICE_RUNTIME_REVISION}', 'read_only': True,
                'cap_drop': ['ALL'], 'environment': {'EMPTY': None}}}})
            text = path.read_text()
            self.assertFalse(text.lstrip().startswith('{'))
            self.assertIn('"services":\n', text)
            self.assertIn('"read_only": true', text)
            self.assertIn('${MICE_RUNTIME_REVISION}', text)

    def test_service_restart_resumes_without_repeating_completed_batches(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            state_root = root / '.mice-update/test'
            state_root.mkdir(parents=True)
            manifest = {'delta': {'images': [], 'files': []}, 'target': {'release': 'new', 'images': {}}}
            prepared = {'active': {'services': {'web': {}, 'frontend': {'depends_on': {'web': {}}}}},
                        'services': ['web', 'frontend'], 'incoming': 'services: {}\n'}
            state = {'done': ['backup', 'images', 'files'], 'history': []}
            with patch.object(update.bundle, 'run') as command, patch.object(update.bundle, 'wait_services'), \
                 patch.object(update, 'inventory', return_value={}), patch.object(update, 'publish_status'):
                update.apply_update(root, 'mice', state_root, root, manifest, prepared, state)
            self.assertEqual(command.call_count, 2)
            self.assertEqual(command.call_args_list[0].args[0][-1], 'web')
            self.assertEqual(command.call_args_list[1].args[0][-1], 'frontend')

    def test_baseline_local_conflict_prevents_application(self):
        baseline = dict(self.manifest(), env_fingerprint='original', enabled=['web'], running=['web'])
        current = copy.deepcopy(baseline)
        current['env_fingerprint'] = 'locally changed'
        with self.assertRaisesRegex(ValueError, 'env_fingerprint'):
            update.check_baseline(current, baseline)

    def test_interrupted_migration_is_not_repeated(self):
        state = {'done': ['backup', 'images', 'files'], 'in_progress': 'migrations'}
        manifest = {'delta': {'images': ['mice-runtime:new']}}
        with tempfile.TemporaryDirectory() as name, patch.object(update, 'write_state'), \
             patch.object(update, 'migrate_if_needed') as migration:
            with self.assertRaisesRegex(ValueError, 'Миграция прервана'):
                update.apply_update(Path(name), 'mice', Path(name), Path(name), manifest, {}, state)
            migration.assert_not_called()

    def test_no_image_package_does_not_load_or_migrate_or_restart(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            state_root = root / '.mice-update/test'
            state_root.mkdir(parents=True)
            stage = root / 'payload'
            stage.mkdir()
            (root / '.env').write_text('SECRET=keep\n')
            (root / 'compose.yaml').write_text('services: {}\n')
            manifest = {'delta': {'images': [], 'files': []}, 'target': {'release': 'new', 'images': {}}}
            prepared = {'compose': 'services: {}\n', 'env': 'SECRET=keep\n', 'active': {'services': {}},
                        'services': [], 'incoming': 'services: {}\n'}
            state = {'done': [], 'history': []}
            with patch.object(update.bundle, 'run') as command, patch.object(update.bundle, 'wait_services'), \
                 patch.object(update, 'inventory', return_value={}), patch.object(update, 'publish_status'), \
                 patch.object(update, 'migrate_if_needed') as migrate:
                update.apply_update(root, 'mice', state_root, stage, manifest, prepared, state)
            command.assert_not_called()
            migrate.assert_not_called()
            self.assertEqual(state['result'], 'success')
            self.assertEqual((root / '.env').read_text(), 'SECRET=keep\n')


if __name__ == '__main__':
    unittest.main()