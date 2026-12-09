"""Offline updater checks with synthetic archives and a mocked target Docker."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "update.sh"
REVISION = "abcdef123456"


def load_updater():
    source = SCRIPT.read_text().split("3<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    namespace = {"__name__": "offline_update_test"}
    exec(compile(source, str(SCRIPT), "exec"), namespace)
    return namespace


def encode(value):
    return json.dumps(value).encode()


def image_digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


class OfflineUpdateTests(unittest.TestCase):
    def setUp(self):
        self.updater = load_updater()
        self.rows = {}
        self.config_ids = {}
        self.entries = []
        self.descriptors = []
        self.files = {}
        self.layers = ["blobs/sha256/" + "f" * 64]
        self.files[self.layers[0]] = b"synthetic layer"
        for component in self.updater["COMPONENTS"]:
            tag = f"mice-{component}:{REVISION}"
            config = encode({"os": "linux", "architecture": "amd64",
                             "rootfs": {"diff_ids": ["sha256:" + "e" * 64]}, "component": component})
            config_id = image_digest(config)
            descriptor = encode({"config": {"digest": config_id},
                                 "layers": [{"digest": "sha256:" + "f" * 64}]})
            manifest_id = image_digest(descriptor)
            config_path = self.updater["blob_path"](config_id)
            self.files[config_path] = config
            self.files[self.updater["blob_path"](manifest_id)] = descriptor
            self.entries.append({"Config": config_path, "Layers": self.layers, "RepoTags": [tag]})
            self.descriptors.append({"digest": manifest_id, "annotations": {"io.containerd.image.name":
                                                                           "docker.io/library/" + tag}})
            self.rows[component] = {"tag": tag, "component": component, "id": manifest_id}
            self.config_ids[tag] = config_id

    def write_tar(self, path, *, oci=True):
        files = dict(self.files, **{"manifest.json": encode(self.entries)})
        if oci:
            files["index.json"] = encode({"manifests": self.descriptors})
        with tarfile.open(str(path), "w") as archive:
            for name, value in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(value)
                archive.addfile(member, io.BytesIO(value))

    def test_classic_package_and_image_specific_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "images.tar"
            classic_rows = {component: dict(row, id=self.config_ids[row["tag"]])
                            for component, row in self.rows.items()}
            self.write_tar(path, oci=False)
            result = self.updater["verify_saved"](path, classic_rows)
            nginx = classic_rows["nginx"]
            self.assertEqual(result[nginx["tag"]], {nginx["id"]})
            with self.assertRaisesRegex(ValueError, "mice-runtime.*манифест сборки ожидает sha256"):
                self.updater["verify_saved"](path, self.rows)

            self.files.pop(self.layers[0])
            self.write_tar(path, oci=False)
            with self.assertRaisesRegex(ValueError, "mice-runtime.*файл .* отсутствует"):
                self.updater["verify_saved"](path, classic_rows)

    def test_prepare_and_apply_containerd_archive_to_classic_store(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as output:
            previous = Path.cwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, previous)
            source = Path(f".ml-performance/main-build-{REVISION}/images.json")
            source.parent.mkdir(parents=True)
            source.write_bytes(encode(list(self.rows.values())))
            by_tag = {row["tag"]: row for row in self.rows.values()}
            loaded = False
            calls = []

            def inspect(tag):
                row = by_tag[tag]
                return {"Id": self.config_ids[tag] if loaded else row["id"], "Os": "linux",
                        "Architecture": "amd64", "RootFS": {"Layers": [None]}, "Config": {"Labels": {
                            "mice.component": row["component"], "org.opencontainers.image.revision": REVISION,
                        }}}

            def run(*args, **kwargs):
                nonlocal loaded
                calls.append(args)
                if args[:2] == ("docker", "save"):
                    self.write_tar(args[3])
                if args[:2] == ("docker", "load"):
                    loaded = True
                if "stdout" in kwargs:
                    kwargs["stdout"].write(b"mocked database dump")

            old_revision = "123456abcdef"
            services = {"web": {"image": "mice-runtime:" + old_revision},
                        "migrate": {"image": "mice-runtime:" + old_revision},
                        "frontend": {"image": "mice-nginx:" + old_revision},
                        "db": {"image": "mice-postgres:" + old_revision},
                        "rabbitmq": {"image": "mice-rabbitmq:" + old_revision}}
            compose = {"services": services, "volumes": {"postgres": {"name": "target-db"}}}
            Path("compose.yaml").write_bytes(encode(compose))
            Path(".env").write_text("# target settings\nTEST_SETTING=original\n")

            def capture(*args):
                if args[:2] == ("git", "show"):
                    return "2026.12.09.4"
                if args[:3] == ("docker", "image", "ls"):
                    return "\n".join(by_tag)  # Existing target tags have classic IDs.
                if args[-4:] == ("ps", "--status", "running", "--services"):
                    return "web\nfrontend\ndb\nrabbitmq"
                self.fail(f"unexpected command: {args}")

            def resolved(base):
                return json.loads(Path(base[base.index("-f") + 1]).read_text())

            with patch.dict(self.updater, inspect=inspect, capture=capture, run=run, resolved=resolved,
                            database_identity=lambda *_: ("target-container", "target-db"),
                            check_migration_direction=lambda *_: None, health=lambda *_: None):
                self.updater["prepare"](None, REVISION)
                archive = Path("MICE-update-2026.12.09.4.tar.gz")
                self.assertTrue(archive.is_file())
                self.assertEqual([line[:5] for line in output.getvalue().splitlines()[:5]],
                                 [f"[{i}/5]" for i in range(1, 6)])
                loaded = True  # Simulate the classic store already containing the same tags.
                self.updater["apply"](archive, yes=True)

            stop = next(i for i, args in enumerate(calls) if "stop" in args)
            self.assertTrue(any(args[:2] == ("docker", "load") for args in calls[:stop]))
            self.assertFalse(any(args[-1] in {"db", "rabbitmq"} for args in calls if "stop" in args))
            self.assertEqual(json.loads(Path("compose.yaml").read_text())["services"]["db"], services["db"])
            self.assertIn("TEST_SETTING=original", Path(".env").read_text())
            self.assertFalse(Path(".mice-update/in-progress").exists())
            os.chdir(previous)
