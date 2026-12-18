"""Targeted stdlib tests; no Docker daemon or live database needed."""
import importlib.util
import json
import io
import tarfile
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import argparse

SPEC = importlib.util.spec_from_file_location(
    'deployment_bundle', Path(__file__).resolve().parents[1] / 'scripts/deployment_bundle.py')
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


class DeploymentTests(unittest.TestCase):
    def test_legacy_semantic_worker_is_mandatory(self):
        config = {'services': {'db': {}, 'semantic': {'profiles': ['semantic'],
                  'depends_on': {'db': {}}}, 'optional': {'profiles': ['other']}}}
        services, batches = bundle.installation_plan(config, [])
        self.assertIn('semantic', services)
        self.assertNotIn('optional', services)
        self.assertLess(next(i for i, batch in enumerate(batches) if 'db' in batch),
                        next(i for i, batch in enumerate(batches) if 'semantic' in batch))

    def test_export_detector_flags_are_dotenv_settings_in_both_bundle_types(self):
        key = 'MICE_SEMANTIC_INFERENCE_ENABLED'
        secret_values = {name: name.lower() + '-secret-value' for name in bundle.CORE_SECRETS}
        for with_images in (False, True):
            with self.subTest(with_images=with_images):
                config = {'services': {
                    'web': {'environment': {key: 'true', 'OTHER': 'keep'}},
                    'semantic': {'environment': {key: 'true'}},
                    'neural': {'environment': {'MICE_HORIZON_INFERENCE_ENABLED': 'false'}},
                }}
                normalized, changes, _ = bundle.portable_export_config(config, secret_values, with_images)
                self.assertEqual(changes[key], 'true')
                self.assertEqual(changes['MICE_HORIZON_INFERENCE_ENABLED'], 'false')
                for name in ('web', 'semantic'):
                    self.assertEqual(normalized['services'][name]['environment'][key], '${' + key + ':-false}')
                self.assertEqual(normalized['services']['web']['environment']['OTHER'], 'keep')
                self.assertEqual(config['services']['web']['environment'][key], 'true')
                self.assertIn(key, bundle.PRODUCTION_OVERRIDES)
                config['services']['semantic']['environment'][key] = 'false'
                with self.assertRaisesRegex(ValueError, key):
                    bundle.portable_export_config(config, secret_values, with_images)

    def test_export_omits_local_ad_mount_in_both_bundle_types(self):
        secret_values = {name: name.lower() + '-secret-value' for name in bundle.CORE_SECRETS}
        for with_images in (False, True):
            with self.subTest(with_images=with_images):
                config = {'services': {'web': {'volumes': [
                    {'type': 'bind', 'source': '/etc/mice/ad', 'target': '/run/mice-ad'},
                    {'type': 'bind', 'source': '/etc/mice/ad/password', 'target': '/run/mice-ad/password'},
                    {'type': 'volume', 'source': 'resources', 'target': '/mice-metrics'},
                ]}}}
                normalized, _, _ = bundle.portable_export_config(config, secret_values, with_images)
                self.assertEqual(normalized['services']['web']['volumes'], config['services']['web']['volumes'][-1:])

    def test_export_omits_local_incident_email_mount_and_settings(self):
        for with_images in (False, True):
            with self.subTest(with_images=with_images):
                host = 'MICE_INCIDENT_SMTP_HOST'
                environment = {key: key.lower() + '-secret' for key in bundle.CORE_SECRETS}
                environment[host] = 'relay.source.example'
                config = {'services': {'notifications': {
                    'environment': {host: environment[host]},
                    'volumes': [{'target': bundle.INCIDENT_EMAIL_SECRET_TARGET, 'source': '/etc/secret'},
                                {'target': '/mice-metrics', 'source': 'resources'}],
                }}}
                bundle.omit_incident_email_secret_mount(config)
                normalized, changes, _ = bundle.portable_export_config(config, environment, with_images)
                self.assertEqual(changes[host], '')
                service = normalized['services']['notifications']
                self.assertEqual(service['environment'][host], '${MICE_INCIDENT_SMTP_HOST:-}')
                self.assertEqual(service['volumes'], [{'target': '/mice-metrics', 'source': 'resources'}])
                self.assertNotIn('/etc/secret', json.dumps(normalized))

    def test_startup_plan_profiles_and_real_dependencies(self):
        config = {'services': {
            'db': {}, 'rabbitmq': {},
            'migrate': {'depends_on': {'db': {}}},
            'parser': {}, 'ocr-surya': {'profiles': ['ocr-surya']},
            'ocr-surya-gateway': {'profiles': ['ocr-surya'], 'depends_on': {'ocr-surya': {}}},
            'detection': {'depends_on': {'migrate': {}, 'rabbitmq': {}}},
            'web': {'depends_on': {'detection': {}}},
            'frontend': {'depends_on': {'web': {'condition': 'service_healthy'}}},
            'smtp': {'profiles': ['smtp']}, 'training': {'profiles': ['training']}}}
        services, batches = bundle.installation_plan(config, ['ocr-surya', 'smtp'])
        self.assertNotIn('training', services)
        positions = {name: index for index, batch in enumerate(batches) for name in batch}
        self.assertEqual(batches[0], ['db', 'rabbitmq'])
        for earlier, later in [('db', 'migrate'), ('migrate', 'parser'),
                               ('ocr-surya', 'ocr-surya-gateway'), ('parser', 'detection'),
                               ('detection', 'web'), ('web', 'frontend'), ('frontend', 'smtp')]:
            self.assertLess(positions[earlier], positions[later])
        config['services']['parser']['depends_on'] = {'web': {}}
        _, batches = bundle.installation_plan(config, [])
        positions = {n: i for i, batch in enumerate(batches) for n in batch}
        self.assertLess(positions['web'], positions['parser'])

    def test_startup_plan_rejects_cycles_and_inactive_required_dependencies(self):
        with self.assertRaisesRegex(ValueError, 'выключена'):
            bundle.installation_plan({'services': {'web': {'depends_on': {'ml': {}}},
                                      'ml': {'profiles': ['ml']}}}, [])
        with self.assertRaisesRegex(ValueError, 'Циклические'):
            bundle.installation_plan({'services': {'a': {'depends_on': {'b': {}}},
                                      'b': {'depends_on': {'a': {}}}}}, [])

    def test_service_states_and_migrate_completion(self):
        def container(status, **extra):
            return {'State': dict(Status=status, ExitCode=0, **extra)}
        self.assertIsNone(bundle.service_problem([container('running', Health={'Status': 'healthy'})]))
        self.assertIsNone(bundle.service_problem([container('exited')], completed=True))
        self.assertIn('exited', bundle.service_problem([container('exited')]))
        self.assertIn('created', bundle.service_problem([container('created')]))
        self.assertIn('отсутствует', bundle.service_problem([]))
        failed = container('running', Health={'Status': 'unhealthy', 'Log': [{'Output': 'connection refused'}]})
        self.assertIn('connection refused', bundle.service_problem([failed]))
        failed['Id'] = 'test-container'
        with patch.object(bundle, 'service_containers', return_value=[failed]), \
             patch.object(bundle.subprocess, 'run', return_value=argparse.Namespace(stdout='connection refused')):
            with self.assertRaisesRegex(ValueError, 'web:.*connection refused'):
                bundle.wait_services('mice', ['web'], timeout=0)

    def test_start_services_does_not_restart_ready_containers(self):
        ready = [{'State': {'Status': 'running'}}]
        with patch.object(bundle, 'service_containers', side_effect=lambda p, n: ready if n == 'db' else []), \
             patch.object(bundle, 'wait_services') as wait, patch.object(bundle, 'run') as run:
            bundle.start_services(['compose'], 'mice', ['db', 'web'])
        run.assert_called_once()
        command = run.call_args[0][0]
        self.assertEqual(command[-1], 'web')
        for flag in ('--no-deps', '--no-recreate', '--no-build'):
            self.assertIn(flag, command)
        self.assertEqual(wait.call_args_list, [
            unittest.mock.call('mice', ['db']),
            unittest.mock.call('mice', ['web']),
        ])

    def test_created_container_prevents_success_and_reports_service(self):
        with patch.object(bundle, 'service_containers', return_value=[{
                'Id': 'created', 'State': {'Status': 'created', 'Error': 'start interrupted'}}]), \
             patch.object(bundle.subprocess, 'run', return_value=argparse.Namespace(stdout='')):
            with self.assertRaisesRegex(ValueError, 'detection: created.*start interrupted'):
                bundle.wait_services('mice', ['detection'], timeout=0)

    def test_production_resume_never_rotates_secrets_or_loads_images(self):
        args = argparse.Namespace(directory='/bundle', project='mice', resume=True)
        with patch.object(bundle.os, 'geteuid', return_value=0), \
             patch.object(bundle, 'install') as install, patch.object(bundle, 'verify') as verify, \
             patch.object(bundle, 'run') as run, patch.object(bundle, 'configure_production_domain') as domain:
            bundle.install_production(args)
        install.assert_called_once_with(args)
        self.assertFalse(args.prepare)
        verify.assert_not_called()
        run.assert_not_called()
        domain.assert_not_called()

    def test_resume_skips_restore_and_migration_and_checks_all_services(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            for filename in ('.env', 'compose.yaml', 'checksums.json'):
                (directory / filename).write_text('{}')
            (directory / 'production-prepared').write_text('mice\n')
            (directory / 'deployment.json').write_text(json.dumps({'images': {}, 'profiles': []}))
            identity = {'project': 'mice', 'env': bundle.digest(directory / '.env'),
                        'compose': bundle.digest(directory / 'compose.yaml'),
                        'payload': bundle.digest(directory / 'checksums.json')}
            path = directory / 'installation-state.json'
            bundle.save_install_state(path, {'identity': identity, 'done': ['migrate', 'restore', 'smtp-gateways']})
            config = {'services': {'db': {'image': 'db'}, 'migrate': {'pull_policy': 'never',
                       'depends_on': {'db': {}}}, 'web': {'depends_on': {'migrate': {}}}},
                      'volumes': {'resources': {'name': 'metrics'}}}
            args = argparse.Namespace(directory=name, project='mice', prepare=False, resume=True)
            with patch.object(bundle, 'verify_payload'), patch.object(bundle.os, 'geteuid', return_value=0), \
                 patch.object(bundle, 'capture', return_value=json.dumps(config)), \
                 patch.object(bundle, 'validate_production_secrets'), patch.object(bundle, 'prepare_temporary_storage'), \
                 patch.object(bundle, 'start_services') as start, patch.object(bundle, 'wait_services') as wait, \
                 patch.object(bundle, 'service_containers', return_value=[{'State': {'Status': 'exited', 'ExitCode': 0}}]), \
                 patch.object(bundle, 'require_empty_project') as empty, patch.object(bundle, 'run') as run:
                bundle.install(args)
                empty.assert_not_called()
                self.assertEqual(start.call_count, 3)
                self.assertFalse(any('restore' in str(call) or 'manage.py' in str(call) for call in run.call_args_list))
                wait.assert_called_once_with('mice', ['db', 'migrate', 'web'])
                state = json.loads(path.read_text())
                self.assertTrue(state['complete'])
                state['in_progress'] = 'restore'
                bundle.save_install_state(path, state)
                with self.assertRaisesRegex(ValueError, 'результат неизвестен'):
                    bundle.install(args)

    def test_layer_depth_limits_and_diagnostics(self):
        bundle.check_layer_depth([('runtime', 100)], bundle.PORTABLE_LAYER_LIMIT, 'export')
        bundle.check_layer_depth([('runtime', 127)], bundle.OVERLAY2_SAFE_LAYER_LIMIT, 'install')
        with self.assertRaisesRegex(ValueError, 'runtime: 332'):
            bundle.check_layer_depth([('runtime', 332)], bundle.PORTABLE_LAYER_LIMIT, 'export')
        with self.assertRaisesRegex(ValueError, 'training: 146'):
            bundle.check_layer_depth([('training', 146)], bundle.OVERLAY2_SAFE_LAYER_LIMIT, 'install')

    def test_archive_depth_counts_manifest_layers_not_tags(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'images.tar'
            manifest = [{'Config': 'config.json', 'RepoTags': ['runtime:a', 'runtime:b'],
                         'Layers': ['layer1', 'layer2']}]
            data = json.dumps(manifest).encode()
            with tarfile.open(str(path), 'w') as archive:
                info = tarfile.TarInfo('manifest.json')
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            self.assertEqual(bundle.archive_layer_depths(path),
                             [('runtime:a', 2), ('runtime:b', 2)])

    def test_rotate_dotenv_without_executing_shell_and_preserve_flags(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / '.env'
            path.write_text('export ADMIN_PASSWORD=old\nADMIN_PASSWORD=duplicate\nCOMPOSE_PROFILES=semantic\n# comment\n')
            bundle.update_env(path, {'ADMIN_PASSWORD': 'new-production-password'})
            text = path.read_text()
            self.assertEqual(text.count('ADMIN_PASSWORD='), 1)
            self.assertIn('COMPOSE_PROFILES=semantic', text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_reject_external_model_symlink(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            source = directory / 'models'
            source.mkdir()
            (directory / 'private').write_text('not a model')
            (source / 'weights').symlink_to('../private')
            with self.assertRaises(ValueError):
                bundle.copy_asset(source, directory / 'copy')

    def test_internal_symlink_and_modes_preserved(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            source = directory / 'models'
            source.mkdir()
            (source / 'weights').write_text('weights')
            (source / 'weights').chmod(0o640)
            (source / 'current').symlink_to('weights')
            target = directory / 'copy'
            bundle.copy_asset(source, target)
            self.assertTrue((target / 'current').is_symlink())
            self.assertEqual((target / 'weights').stat().st_mode & 0o777, 0o640)

    def test_manifest_allows_only_intentional_env_change(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / '.env').write_text('source')
            (directory / 'compose.yaml').write_text('{}')
            manifest = {n: bundle.digest(directory / n) for n in ('.env', 'compose.yaml')}
            (directory / 'checksums.json').write_text(json.dumps(manifest))
            (directory / '.env').write_text('production')
            bundle.verify_payload(directory, allow_env_change=True)
            (directory / 'compose.yaml').write_text('modified')
            with self.assertRaises(ValueError):
                bundle.verify_payload(directory, allow_env_change=True)


if __name__ == '__main__':
    unittest.main()