"""Standard-library safety regression tests; no Docker/DB mutations."""
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import copy
from pathlib import Path
from unittest.mock import patch

import build_bundle as builder
import prepare_clean_context as clean
import local_detectors as models


class BuilderTests(unittest.TestCase):
    def test_clean_context_filter_excludes_testing_and_keeps_management(self):
        for path in ("app/test_ml.py", "records/tests.py", "Trainer/datasets/train.json",
                     "app/__pycache__/module.pyc", "test-data/results/report.json"):
            self.assertFalse(clean.allowed(Path(path)), path)
        for path in ("records/trainer_views.py", "app/ml_engines.py", "records/management/commands/initialize_mice.py"):
            self.assertTrue(clean.allowed(Path(path)), path)

    def test_explicit_image_plan_preserves_production_inventory(self):
        original = {"web": {"Image": "sha256:" + "a" * 64}}
        before = copy.deepcopy(original)
        plan = {"web": {"from": original["web"]["Image"], "to": "sha256:" + "b" * 64,
                        "reason": "clean offline runtime"}}
        with patch.object(builder, "query", return_value=[{}]):
            selected, changes = builder.select_export_images(original, plan)
        self.assertEqual(original, before)
        self.assertEqual(selected["web"]["Image"], plan["web"]["to"])
        self.assertEqual(len(changes), 1)

    def test_image_plan_rejects_stale_source_and_mutable_target(self):
        original = {"web": {"Image": "sha256:" + "a" * 64}}
        for spec in ({"from": "old", "to": "sha256:" + "b" * 64, "reason": "clean"},
                     {"from": original["web"]["Image"], "to": "mice-runtime:latest", "reason": "clean"}):
            with self.assertRaises(RuntimeError):
                builder.select_export_images(original, {"web": spec})

    def test_dependency_dataset_module_is_not_customer_dataset(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "images.tar"
            identity = self.image_archive(path, "app/.venv/lib/python3.12/site-packages/datasets/arrow_dataset.py")
            self.assertEqual(builder.audit_images(path, {identity: {}})["privacy_audit"], "passed")

    def test_runtime_build_has_no_benchmark_copy(self):
        dockerfile = (builder.ROOT / "Dockerfile.django").read_text()
        self.assertNotIn("COPY test-data", dockerfile)
        self.assertNotIn("COPY scripts ./scripts", dockerfile)
        ignore = (builder.ROOT / ".dockerignore").read_text().splitlines()
        for entry in ("test-data", "Trainer", "**/datasets", "**/results*", "**/reports"):
            self.assertIn(entry, ignore)

    def test_missing_image_reports_services_without_tag_fallback(self):
        from types import SimpleNamespace
        with patch.object(builder.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "web.*no tag substitution"):
                builder.preflight_images({"web": {"Image": "sha256:missing"}})

    def test_credentials_are_templates(self):
        env = builder.safe_environment({"DJANGO_SECRET_KEY": "live-secret",
                                       "POSTGRES_PASSWORD": "live-password",
                                       "MICE_BROKER_URL": "amqp://live:password@rabbitmq/mice"})
        self.assertNotIn("live", json.dumps(env))
        self.assertEqual(env["POSTGRES_PASSWORD"], "${MICE_DB_PASSWORD}")

    def test_external_endpoint_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "External endpoint"):
            builder.safe_environment({"MICE_PARSER_URL": "https://external.invalid"})

    def test_unknown_credentials_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "credential"):
            builder.safe_environment({"CUSTOM_API_KEY": "private"})

    def test_model_mount_rejects_dataset_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "source", Path(folder) / "target"
            source.mkdir()
            target.mkdir()
            (source / "dataset").mkdir()
            with self.assertRaisesRegex(RuntimeError, "Unsafe model"):
                builder.copy_models(source, target)
            (source / "dataset").rmdir()
            (source / "weights.bin").symlink_to("/etc/passwd")
            with self.assertRaisesRegex(RuntimeError, "Unsafe model"):
                builder.copy_models(source, target)

    def test_base_discovery_empty_mount_shared_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "Mice"
            base = source / "data/models/rubert"
            base.mkdir(parents=True)
            (base / "1_Pooling").mkdir()
            (base / "config.json").write_text('{"model_type":"bert"}')
            (base / "tokenizer_config.json").write_text('{}')
            (base / "tokenizer.json").write_text('{}')
            (base / "modules.json").write_text('[{"type":"sentence_transformers.models.Pooling","path":"1_Pooling"}]')
            (base / "1_Pooling/config.json").write_text('{}')
            (base / "model.safetensors").write_bytes(b"fixture weights")
            (base / "training.json").write_text('{"private":"not exported"}')
            empty = root / "empty"
            empty.mkdir()
            containers = {"neural": {"Mounts": [{"Type":"bind","Source":str(empty),
                                                  "Destination":"/opt/neural-models"}]}}
            with patch.dict(models.os.environ, {}, clear=True):
                found = models.neural_bases(source, containers)
            stage = root / "stage"
            mounts = models.stage_neural_bases(found, stage)
            self.assertEqual(len(mounts), 2)
            self.assertEqual(mounts[0]["Source"], mounts[1]["Source"])
            self.assertEqual({m["Destination"] for m in mounts},
                             {"/opt/neural-models/rubert", "/opt/neural-models/setfit"})
            self.assertFalse(list(stage.rglob("training.json")))
            self.assertEqual(len(list(stage.rglob("model.safetensors"))), 1)
            (base / "modules.json").unlink()
            with patch.dict(models.os.environ, {}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "setfit"):
                    models.neural_bases(source, containers)

    def test_base_model_explicit_missing_override_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(models.os.environ, {"MICE_OFFLINE_RUBERT_DIR": folder}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "rubert"):
                    models.neural_bases(Path(folder), {})

    def image_archive(self, path, filename):
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode="w") as archive:
            info = tarfile.TarInfo(filename)
            info.size = 4
            archive.addfile(info, io.BytesIO(b"data"))
        raw = layer.getvalue()
        config = json.dumps({"rootfs": {"diff_ids": ["sha256:" + hashlib.sha256(raw).hexdigest()]}}).encode()
        identity = "sha256:" + hashlib.sha256(config).hexdigest()
        manifest = json.dumps([{"Config": "config.json", "Layers": ["layer.tar"]}]).encode()
        with tarfile.open(path, "w") as archive:
            for name, content in (("config.json", config), ("manifest.json", manifest), ("layer.tar", raw)):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return identity

    def test_image_audit_rejects_test_results_in_lower_layer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "images.tar"
            identity = self.image_archive(path, "app/test-data/results-benchmark/config.json")
            with self.assertRaisesRegex(RuntimeError, "Prohibited data"):
                builder.audit_images(path, {identity: {}})

    def test_image_audit_accepts_application_code(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "images.tar"
            identity = self.image_archive(path, "app/records/models.py")
            self.assertEqual(builder.audit_images(path, {identity: {}})["privacy_audit"], "passed")

    def test_failed_build_preserves_previous_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            previous = output / "old.tar.gz"
            previous.write_bytes(b"previous release")
            with patch.object(builder, "discover", side_effect=RuntimeError("missing project")):
                with self.assertRaises(RuntimeError):
                    builder.build(output=output)
            self.assertEqual(previous.read_bytes(), b"previous release")
            self.assertFalse(list(output.glob(".mice-offline-work-*")))


if __name__ == "__main__":
    unittest.main()