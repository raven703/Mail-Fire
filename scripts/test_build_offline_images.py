import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import build_offline_images as build
from scripts import recover_offline_seed as recovery


SEED_ID = 'sha256:' + 'a' * 64
RELEASE_ID = 'sha256:' + 'b' * 64
REVISION = 'c' * 40
SOURCE_SHA = 'd' * 64


def image(image_id, layer_names, labels, tags=()):
    return {'Id': image_id, 'RootFS': {'Layers': layer_names},
            'Config': {'Labels': labels, 'User': '10001:10001'}, 'RepoTags': tags}


class OfflineBuildTests(unittest.TestCase):
    def setUp(self):
        self.seed = image(SEED_ID, ['base'], {'mice.dependency.component': 'runtime',
                                            'mice.dependency.revision': REVISION})
        self.tag = f'mice-runtime:{REVISION[:12]}'
        self.release = image(RELEASE_ID, ['base', 'source'], {
            'mice.component': 'runtime', 'mice.seed.id': SEED_ID,
            'mice.source.sha256': SOURCE_SHA, build.REVISION_LABEL: REVISION,
        }, [self.tag])

    def test_require_full_unique_seed_ids(self):
        self.assertEqual(build.parse_bases([f'runtime={SEED_ID}']), {'runtime': SEED_ID})
        for value in ('runtime=mice-runtime:previous', 'runtime=sha256:abc', 'other=' + SEED_ID):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'full local'):
                build.parse_bases([value])
        with self.assertRaisesRegex(ValueError, 'specify one'):
            build.parse_bases([f'runtime={SEED_ID}'] * 2)

    @patch.object(build, 'output', return_value='')
    def test_seed_validates_origin_depth_and_lock_revision(self, git):
        build.validate_seed('runtime', self.seed, '', REVISION)
        git.assert_called_once_with('git', 'diff', '--name-only', REVISION, REVISION, '--',
                                    *build.RUNTIME_LOCKS)
        with self.assertRaisesRegex(ValueError, 'application image'):
            build.validate_seed('runtime', self.release, RELEASE_ID, REVISION)
        with self.assertRaisesRegex(ValueError, 'provenance'):
            build.validate_seed('neural', self.seed, '', REVISION)
        deep = copy.deepcopy(self.seed)
        deep['RootFS']['Layers'] = ['base'] * (build.PORTABLE_LAYER_LIMIT - 2)
        with self.assertRaisesRegex(ValueError, 'layer budget'):
            build.validate_seed('runtime', deep, '', REVISION)
        git.return_value = 'runtime/requirements.ubuntu.lock'
        with self.assertRaisesRegex(ValueError, 'dependency locks changed'):
            build.validate_seed('runtime', self.seed, '', REVISION)

    def test_build_and_reuse_require_seed_prefix_and_source_only_layer_count(self):
        build.validate_result('runtime', self.release, self.seed, SOURCE_SHA, REVISION)
        for chain, message in ((['wrong', 'source'], 'does not extend'),
                               (['base'] + ['source'] * 4, 'more layers than'),
                               (['base'] + ['source'] * build.PORTABLE_LAYER_LIMIT, 'limit is')):
            with self.subTest(chain=chain), self.assertRaisesRegex(ValueError, message):
                result = copy.deepcopy(self.release)
                result['RootFS']['Layers'] = chain
                build.validate_result('runtime', result, self.seed, SOURCE_SHA, REVISION)

    @patch.object(build, 'output', return_value='deep\nvalid')
    @patch.object(build, 'inspect_image')
    def test_reuse_skips_deep_candidate_and_uses_its_verified_tag(self, inspect, _):
        deep = copy.deepcopy(self.release)
        deep['RootFS']['Layers'] += ['source'] * build.PORTABLE_LAYER_LIMIT
        self.release['RepoTags'].insert(0, 'unrelated:tag')
        inspect.side_effect = [deep, self.release]
        self.assertEqual(build.reusable_image('runtime', self.seed, SOURCE_SHA),
                         (self.release, self.tag))

    def test_recovery_keeps_docker_runtime_config_and_records_origin(self):
        runtime = {**self.release['Config'], 'Entrypoint': ['/entry'], 'Cmd': ['run'],
                   'Healthcheck': {'Test': ['CMD', 'check']}, 'Env': ['A=1'],
                   'WorkingDir': '/app', 'StopSignal': 'SIGTERM'}
        config = {'config': runtime, 'architecture': 'amd64', 'os': 'linux',
                  'rootfs': {'diff_ids': build.layers(self.release)}}
        seed = recovery.seed_config('runtime', self.release, copy.deepcopy(config))
        self.assertEqual({key: value for key, value in seed['config'].items() if key != 'Labels'},
                         {key: value for key, value in runtime.items() if key != 'Labels'})
        self.assertEqual(seed['config']['Labels']['mice.dependency.source'], RELEASE_ID)
        self.assertFalse(set(build.RELEASE_LABELS) & set(seed['config']['Labels']))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / 'layer').write_bytes(b'test layer')
            recovery.write_seed(path / 'seed.tar', path / 'layer', seed, self.tag)
            config_id = recovery.sha256(json.dumps(seed, separators=(',', ':'), sort_keys=True).encode())
            self.assertEqual(recovery.archived_config(path / 'seed.tar', self.tag, config_id), seed)


if __name__ == '__main__':
    unittest.main()
