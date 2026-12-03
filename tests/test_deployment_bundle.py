"""Targeted stdlib tests; no Docker daemon or live database needed."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    'deployment_bundle', Path(__file__).resolve().parents[1] / 'scripts/deployment_bundle.py')
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


class DeploymentTests(unittest.TestCase):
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