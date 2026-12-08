"""Host-only release tests; no Docker daemon required."""
import ast
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_version as release

ROOT = Path(__file__).resolve().parents[1]


def manifest(version="2026.12.08.1", revision="a" * 40):
    return {"release": version, "revision": revision, "images": [
        {"component": c, "tag": "mice-" + c + ":123456789abc", "id": "sha256:" + "b" * 64}
        for c in release.COMPONENTS]}


class ReleaseTests(unittest.TestCase):
    def test_calendar_order(self):
        self.assertLess(release.version_key("2026.12.08.9"),
                        release.version_key("2026.12.08.10"))
        self.assertLess(release.version_key("2026.12.31.10"),
                        release.version_key("2027.01.01.1"))
        for bad in ("2026.02.30.1", "2026.12.08.0", "2026.12.8.1", "abc"):
            with self.assertRaises(ValueError):
                release.version_key(bad)

    def test_downgrade_and_version_reuse(self):
        old = manifest("2026.12.08.2")
        with self.assertRaisesRegex(ValueError, "downgrade"):
            release.check_upgrade(old, manifest())
        with self.assertRaisesRegex(ValueError, "increase VERSION"):
            release.check_upgrade(old, manifest("2026.12.08.2", "c" * 40))
        release.check_upgrade(old, manifest("2026.12.08.3", "c" * 40))
        release.check_upgrade(old, old)
        release.check_upgrade(None, old)

    def test_partial_build_is_not_installable(self):
        data = manifest()
        data["images"].pop()
        with self.assertRaisesRegex(ValueError, "eight"):
            release.require_complete(data)

    def test_record_uses_committed_release_not_component_revision(self):
        data = manifest()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "release.json"
            release.build_record(path, data["revision"], data["release"], data["images"])
            self.assertEqual(release.read(path), data)

    def test_verify_config_accepts_reused_image_tags(self):
        data = manifest()
        config = {"services": {name: {"image": "mice-" + c + ":123456789abc"}
                               for name, c in (("web", "runtime"), ("migrate", "runtime"),
                                               ("frontend", "nginx"), ("analysis", "runtime"))}}
        with patch.object(release, "capture", return_value="sha256:" + "b" * 64):
            release.verify_config(data, config)
            config["services"]["web"]["image"] = "mice-runtime:111111111111"
            with self.assertRaises(ValueError):
                release.verify_config(data, config)

    def test_publish_refuses_mismatched_runtime(self):
        data = manifest()
        with patch.object(release, "compose_config"), patch.object(release, "verify_config"), \
             patch.object(release, "inspect_services", return_value=[
                 {"service": "web", "status": "mismatch"}]), \
             patch.object(release, "write_shared") as write:
            with self.assertRaisesRegex(ValueError, "web"):
                release.publish([], data)
            write.assert_not_called()

    def test_publish_clears_pending_only_after_verification(self):
        data = manifest()
        with patch.object(release, "compose_config"), patch.object(release, "verify_config"), \
             patch.object(release, "inspect_services", return_value=[
                 {"service": "web", "status": "match"}]), \
             patch.object(release, "write_shared") as write:
            release.publish([], data)
            self.assertEqual(write.call_args[0][2], release.RECORD)
            self.assertTrue(write.call_args[1]["clear_pending"])
            self.assertIn("verified_at", write.call_args[0][1])

    def test_service_snapshot_compares_exact_ids(self):
        data = manifest()
        config = {"services": {"web": {"image": "mice-runtime:123456789abc"},
                               "migrate": {"image": "mice-runtime:123456789abc"}}}
        web = {"Image": data["images"][0]["id"], "Config": {"Labels": {}},
               "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}}}
        migration = {"Image": data["images"][0]["id"], "Config": {"Labels": {}},
                     "State": {"Running": False, "Status": "exited", "ExitCode": 0}}
        def capture(*args):
            if args[0] == "docker" and args[1] == "inspect":
                return json.dumps([web if args[-1] == "web-id" else migration])
            return args[-1] + "-id"
        with patch.object(release, "capture", side_effect=capture):
            rows = release.inspect_services(["docker", "compose"], data, config)
            self.assertTrue(all(row["status"] == "match" for row in rows))
            web["Image"] = "sha256:" + "c" * 64
            rows = release.inspect_services(["docker", "compose"], data, config)
            self.assertEqual(next(row for row in rows if row["service"] == "web")["status"], "mismatch")

    def test_embedded_helper_matches_source(self):
        script = (ROOT / "update.sh").read_text()
        line = next(line for line in script.splitlines() if line.startswith("exec(compile("))
        node = ast.parse(line).body[0].value.args[0].args[0]
        self.assertEqual(ast.literal_eval(node), (ROOT / "scripts/release_version.py").read_text())


if __name__ == "__main__":
    unittest.main()
