"""Host-side production transfer contracts; no Docker daemon required."""
import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import deployment_bundle as bundle


class ProductionTransferTests(unittest.TestCase):
    def test_import_resource_defaults(self):
        root = Path(__file__).resolve().parents[1]
        compose = (root / 'compose.yaml').read_text()
        self.assertIn('mem_limit: ${MICE_WEB_MEMORY:-2g}', compose)
        for name in ('web-tmp', 'frontend-tmp'):
            self.assertIn('device: /var/tmp/mice/' + name, compose)
        self.assertIn('MICE_WEB_MEMORY', bundle.PRODUCTION_OVERRIDES)

    def test_temporary_storage_permissions_and_free_space(self):
        with tempfile.TemporaryDirectory(dir='/home/user/Mice') as tmp:
            root = Path(tmp) / 'mice'
            usage = argparse.Namespace(free=6 * 1024 ** 3)
            with patch.object(bundle.os, 'geteuid', return_value=0), \
                 patch.object(bundle.os, 'chown') as chown, \
                 patch.object(bundle.shutil, 'disk_usage', return_value=usage):
                bundle.prepare_temporary_storage(root)
                self.assertEqual(root.stat().st_mode & 0o7777, 0o755)
                for name in ('web-tmp', 'frontend-tmp'):
                    self.assertEqual((root / name).stat().st_mode & 0o7777, 0o1777)
                self.assertEqual(chown.call_count, 3)
                for call in chown.call_args_list:
                    self.assertEqual(call.args[1:], (0, 0))
                usage.free -= 1
                with self.assertRaisesRegex(ValueError, 'at least 6 GiB'):
                    bundle.prepare_temporary_storage(root)

    def test_temporary_storage_rejects_nonroot_and_symlinks(self):
        with patch.object(bundle.os, 'geteuid', return_value=1000):
            with self.assertRaisesRegex(ValueError, 'as root'):
                bundle.prepare_temporary_storage()
        with tempfile.TemporaryDirectory(dir='/home/user/Mice') as tmp:
            root = Path(tmp) / 'mice'
            root.symlink_to(tmp, target_is_directory=True)
            with patch.object(bundle.os, 'geteuid', return_value=0):
                with self.assertRaisesRegex(ValueError, 'symlinks'):
                    bundle.prepare_temporary_storage(root)

    def test_python37_path_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(bundle.is_relative_to(root, root))
            self.assertTrue(bundle.is_relative_to(root / 'child', root))
            self.assertFalse(bundle.is_relative_to(root.parent / (root.name + '-other'), root))
            child = root / 'file'
            bundle.unlink_if_exists(child)
            child.write_text('data')
            bundle.unlink_if_exists(child)
            self.assertFalse(child.exists())

    def test_manifest_still_rejects_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'checksums.json').write_text(json.dumps({'../outside': 'bad'}))
            for verify in (bundle.verify, bundle.verify_payload):
                with self.assertRaisesRegex(ValueError, 'Unsafe manifest path'):
                    verify(root)

    def test_validate_secrets_from_resolved_compose_config(self):
        secret = 'a' * 32
        config = {'services': {
            'db': {'environment': {'POSTGRES_PASSWORD': secret}},
            'rabbitmq': {'environment': {'RABBITMQ_DEFAULT_PASS': secret}},
            'migrate': {'environment': {'DJANGO_SECRET_KEY': secret,
                                       'MICE_DB_PASSWORD': secret,
                                       'ADMIN_PASSWORD': secret}},
        }}
        bundle.validate_production_secrets(config)
        config['services']['migrate']['environment']['MICE_DB_PASSWORD'] = 'b' * 32
        with self.assertRaisesRegex(ValueError, 'passwords differ'):
            bundle.validate_production_secrets(config)
        config['services']['rabbitmq']['environment']['RABBITMQ_DEFAULT_PASS'] = ''
        with self.assertRaisesRegex(ValueError, 'MICE_RABBIT_PASSWORD'):
            bundle.validate_production_secrets(config)

    def test_production_dns_name_keeps_local_healthchecks(self):
        self.assertEqual(bundle.production_allowed_hosts('MICE.Example.Internal.'),
                         'localhost,127.0.0.1,mice.example.internal')
        for invalid in ('*', '.example.internal', 'https://mice.example.internal',
                        'mice.example.internal:8080', 'a/b', 'a..b'):
            with self.assertRaises(ValueError):
                bundle.production_allowed_hosts(invalid)

    def test_dns_prompt_and_explicit_argument(self):
        args = argparse.Namespace(domain=None, set=[])
        with patch.object(bundle.sys.stdin, 'isatty', return_value=True), \
             patch('builtins.input', return_value='mice.example.internal'):
            bundle.configure_production_domain(args)
        self.assertEqual(args.set, ['DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,mice.example.internal'])
        args = argparse.Namespace(domain='mice.prod.internal', set=[])
        with patch('builtins.input', side_effect=AssertionError('unexpected prompt')):
            bundle.configure_production_domain(args)
        self.assertEqual(args.set, ['DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,mice.prod.internal'])

    def test_dns_noninteractive_and_explicit_override(self):
        args = argparse.Namespace(domain=None, set=[])
        with patch.object(bundle.sys.stdin, 'isatty', return_value=False), \
             patch('builtins.input', side_effect=AssertionError('unexpected prompt')):
            bundle.configure_production_domain(args)
        self.assertEqual(args.set, [])
        args = argparse.Namespace(domain=None, set=['DJANGO_ALLOWED_HOSTS=localhost,custom.internal'])
        bundle.configure_production_domain(args)
        self.assertEqual(args.set, ['DJANGO_ALLOWED_HOSTS=localhost,custom.internal'])

    def test_export_resets_landlock_fallback_and_parameterizes_services(self):
        config = {'services': {
            'parser': {'environment': {bundle.LANDLOCK_ENV: 'true', 'OTHER': 'keep'}},
            'ocr-parser': {},
            'ocr-surya': {'environment': {bundle.LANDLOCK_ENV: 'true'}},
            'web': {'environment': {}},
        }}
        changes = {bundle.LANDLOCK_ENV: 'true'}
        bundle.parameterize_landlock(config, changes)
        self.assertEqual(changes[bundle.LANDLOCK_ENV], 'false')
        for service in bundle.LANDLOCK_SERVICES:
            self.assertEqual(config['services'][service]['environment'][bundle.LANDLOCK_ENV],
                             '${MICE_LANDLOCK_ALLOW_FALLBACK:-false}')
        self.assertEqual(config['services']['parser']['environment']['OTHER'], 'keep')
        self.assertNotIn(bundle.LANDLOCK_ENV, config['services']['web']['environment'])

    def test_landlock_interactive_requires_full_yes(self):
        args = argparse.Namespace(set=[], allow_landlock_fallback=False)
        with patch.object(bundle.sys.stdin, 'isatty', return_value=True):
            for answer, expected in (('', 'false'), ('no', 'false'), ('YES', 'true')):
                with patch('builtins.input', return_value=answer):
                    self.assertEqual(bundle.choose_landlock_policy(args), expected)
            with patch('builtins.input', side_effect=['y', 'no']):
                self.assertEqual(bundle.choose_landlock_policy(args), 'false')

    def test_landlock_noninteractive_defaults_closed_and_explicit_flag(self):
        args = argparse.Namespace(set=[], allow_landlock_fallback=False)
        with patch.object(bundle.sys.stdin, 'isatty', return_value=False), \
             patch('builtins.input', side_effect=AssertionError('unexpected prompt')):
            self.assertEqual(bundle.choose_landlock_policy(args), 'false')
            args.allow_landlock_fallback = True
            self.assertEqual(bundle.choose_landlock_policy(args), 'true')
        args.set = [bundle.LANDLOCK_ENV + '=true']
        with self.assertRaises(ValueError):
            bundle.choose_landlock_policy(args)

    def test_smtp_gateway_only_from_active_project_bridge(self):
        config = {'services': {'smtp': {'ports': [{'target': 2525}],
                  'profiles': ['smtp'], 'networks': {'default': {}, 'internal': {}, 'foreign': {}}}},
                  'networks': {key: {'name': 'mice_' + key}
                               for key in ('default', 'internal', 'foreign')}}
        bridge = {'Driver': 'bridge', 'Internal': False,
                  'Labels': {'com.docker.compose.project': 'mice'},
                  'IPAM': {'Config': [{'Subnet': '172.20.0.0/16', 'Gateway': '172.20.0.1'},
                                      {'Subnet': 'fd00::/64', 'Gateway': 'fd00::1'}]}}
        with patch.object(bundle, 'inspect', side_effect=[
                bridge, dict(bridge, Internal=True),
                dict(bridge, Labels={'com.docker.compose.project': 'other'})]) as inspect:
            self.assertEqual(bundle.smtp_bridge_gateways(config, 'mice', []), [])
            inspect.assert_not_called()
            self.assertEqual(bundle.smtp_bridge_gateways(config, 'mice', ['smtp']),
                             [('mice_default', '172.20.0.0/16', '172.20.0.1/32'),
                              ('mice_default', 'fd00::/64', 'fd00::1/128')])

    def test_smtp_gateway_prompt_requires_yes_and_never_prompts_without_tty(self):
        config = {'services': {'smtp': {'pull_policy': 'never'}}}
        gateways = [('mice_default', '172.20.0.0/16', '172.20.0.1/32')]
        base = ['docker', 'compose']
        directory = Path('/bundle-test')
        with patch.object(bundle, 'smtp_bridge_gateways', return_value=gateways) as discover, \
             patch.object(Path, 'read_bytes', return_value=b'helper source') as read_helper, \
             patch.object(bundle, 'run') as run:
            with patch.object(bundle.sys.stdin, 'isatty', return_value=False), \
                 patch('builtins.input', side_effect=AssertionError('unexpected prompt')):
                bundle.offer_smtp_gateways(base, directory, config, 'mice', ['smtp'])
            discover.assert_not_called()
            run.assert_not_called()
            with patch.object(bundle.sys.stdin, 'isatty', return_value=True):
                for answer in ('', 'no', 'y'):
                    with patch('builtins.input', return_value=answer):
                        bundle.offer_smtp_gateways(base, directory, config, 'mice', ['smtp'])
                    run.assert_not_called()
                with patch('builtins.input', return_value='yes'):
                    bundle.offer_smtp_gateways(base, directory, config, 'mice', ['smtp'])
            run.assert_called_once()
            command = run.call_args[0][0]
            self.assertEqual(command[-2], 'smtp-add-gateways')
            self.assertEqual(json.loads(command[-1]), ['172.20.0.1/32'])
            self.assertIn('--no-deps', command)
            self.assertNotIn('-v', command)
            self.assertEqual(command[-3], '-')
            self.assertEqual(run.call_args.kwargs['input'], b'helper source')
            read_helper.assert_called_once()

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
                 patch.object(bundle, 'archive_image_ids', return_value={}), \
                 patch.object(bundle, 'require_empty_project'), \
                 patch.object(bundle, 'prepare_temporary_storage', side_effect=lambda: actions.append('storage')), \
                 patch.object(bundle, 'install', side_effect=lambda a: actions.append('prepare' if a.prepare else 'restore')), \
                 patch.object(bundle, 'run', side_effect=lambda a: actions.append(a)):
                bundle.install_production(args)
            self.assertEqual(actions, ['storage', 'prepare', ['docker', 'load', '-i', directory / 'images.tar'], 'restore'])


if __name__ == '__main__':
    unittest.main()
