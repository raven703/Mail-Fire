"""Offline updater checks with synthetic archives and a mocked target Docker."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch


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

    def test_preflight_direction_checks_readiness_before_update(self):
        local = Mock()
        with patch.dict(self.updater, compose_run_local=local):
            self.updater['check_migration_direction'](['docker', 'compose'])
        self.assertEqual(local.call_args.args[-1], 'check_update_ready')
        self.assertEqual(local.call_count, 3)

    def test_deploy_preflight_precedes_stop_and_migration(self):
        source = (SCRIPT.parent / 'deploy.sh').read_text()
        first = source.index('web manage.py check_update_ready')
        stop = source.index('docker compose stop -t 60')
        second = source.index('web manage.py check_update_ready', first + 1)
        migration = source.index('--exit-code-from migrate migrate')
        self.assertLess(first, stop)
        self.assertLess(stop, second)
        self.assertLess(second, migration)
        self.assertIn('docker compose start "${SERVICES[@]}"', source[second:migration])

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

    def nested_redis_archive(self, *, mismatch=False, second_leaf=False):
        tag = "redis:7.4.12-alpine3.22"
        runtime = self.rows["runtime"]
        leaf = runtime["id"]
        config = self.config_ids[runtime["tag"]]
        entry = next(entry for entry in self.entries if runtime["tag"] in entry["RepoTags"])
        self.entries = [dict(entry, RepoTags=["docker.io/library/" + tag])]
        children = [
            {"digest": "sha256:" + "1" * 64, "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": "sha256:" + "2" * 64, "platform": {"os": "unknown", "architecture": "unknown"},
             "annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
            {"digest": leaf, "platform": {"os": "linux", "architecture": "amd64"}},
        ]
        if mismatch:
            children[-1]["digest"] = self.rows["nginx"]["id"]
        if second_leaf:
            duplicate = encode({"config": {"digest": config}, "layers": [{"digest": "sha256:" + "f" * 64}],
                                "annotations": {"variant": "another"}})
            duplicate_id = image_digest(duplicate)
            self.files[self.updater["blob_path"](duplicate_id)] = duplicate
            children.append({"digest": duplicate_id, "platform": {"os": "linux", "architecture": "amd64"}})
        nested = encode({"schemaVersion": 2, "mediaType": "application/vnd.docker.distribution.manifest.list.v2+json",
                         "manifests": children})
        nested_id = image_digest(nested)
        self.files[self.updater["blob_path"](nested_id)] = nested
        # A second index level must also be resolved and authenticated.
        root = encode({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                       "manifests": [{"digest": nested_id}]})
        root_id = image_digest(root)
        self.files[self.updater["blob_path"](root_id)] = root
        self.descriptors = [{"digest": root_id, "annotations": {"io.containerd.image.name": "docker.io/library/" + tag}}]
        return tag, config, leaf, nested_id, root_id

    def test_redis_nested_index_accepts_verified_platform_ids(self):
        tag, config, leaf, nested, root = self.nested_redis_archive()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workspace-cache.tar"
            self.write_tar(path)
            for identity in (root, nested, leaf, config):
                result = self.updater["verify_saved"](path, {"cache": {"tag": tag, "id": identity}})
                self.assertEqual(result[tag], {config, leaf, nested, root})

    def test_redis_nested_index_rejects_missing_or_corrupted_amd64(self):
        tag, config, leaf, nested, root = self.nested_redis_archive()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workspace-cache.tar"
            rows = {"cache": {"tag": tag, "id": root}}
            member = self.updater["blob_path"](leaf)
            original = self.files.pop(member)
            self.write_tar(path)
            with self.assertRaisesRegex(ValueError, "нет сохранённого манифеста linux/amd64"):
                self.updater["verify_saved"](path, rows)
            self.files[member] = original + b"bad"
            self.write_tar(path)
            with self.assertRaisesRegex(ValueError, "контрольная сумма манифеста OCI"):
                self.updater["verify_saved"](path, rows)
            self.files[member] = original
            self.files[self.updater["blob_path"](nested)] += b"bad"
            self.write_tar(path)
            with self.assertRaisesRegex(ValueError, "контрольная сумма манифеста OCI"):
                self.updater["verify_saved"](path, rows)

    def test_redis_nested_index_rejects_other_image_and_ambiguous_leaf(self):
        for options, message in (({"mismatch": True}, "нет сохранённого манифеста linux/amd64"),
                                 ({"second_leaf": True}, "неоднозначный OCI-индекс")):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as tmp:
                self.setUp()
                tag, config, leaf, nested, root = self.nested_redis_archive(**options)
                path = Path(tmp) / "workspace-cache.tar"
                self.write_tar(path)
                with self.assertRaisesRegex(ValueError, message):
                    self.updater["verify_saved"](path, {"cache": {"tag": tag, "id": config}})

    def test_selects_latest_complete_compatible_commit_and_rejects_application_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, previous)

            def git(*args):
                return subprocess.check_output(["git", *args], text=True).strip()

            def commit(path, contents):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_text(contents)
                git("add", path)
                git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", path)
                return git("rev-parse", "HEAD")

            def manifest(revision, rows):
                path = Path(".ml-performance") / ("main-build-" + revision[:12])
                path.mkdir(parents=True)
                (path / "images.json").write_bytes(encode(list(rows)))
                (path / "source-revision.txt").write_text(revision + "\n")

            git("init", "-q")
            initial = commit("app/feature.py", "original")
            complete = commit("update.sh", "first")
            latest = commit("prepare-update.sh", "second")
            manifest(initial, self.rows.values())
            manifest(complete, self.rows.values())
            manifest(latest, [self.rows["nginx"]])
            # File timestamps can disagree with the order of Git commits.
            os.utime(f".ml-performance/main-build-{initial[:12]}/images.json", (2_000_000_000,) * 2)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                revision, rows = self.updater["select_build"]()
            self.assertEqual(revision, complete[:12])
            self.assertEqual(set(rows), set(self.rows))
            self.assertIn(f"Пропущена неполная сборка {latest[:12]}", output.getvalue())

            Path("app/feature.py").write_text("unsaved change")
            with self.assertRaisesRegex(ValueError, "незакоммиченные.*app/feature.py"):
                self.updater["select_build"]()

            commit("app/feature.py", "new implementation")
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(ValueError, "устарела.*app/feature.py.*build.sh"):
                    self.updater["select_build"]()

            os.chdir(previous)

    def test_prepare_and_apply_containerd_archive_to_classic_store(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as output:
            previous = Path.cwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, previous)
            by_tag = {row["tag"]: row for row in self.rows.values()}
            loaded = False
            calls = []

            def compose_run_local(_base, _service, *args, **kwargs):
                calls.append(args)

            def inspect(tag):
                if tag == 'redis:7.4.12-alpine3.22':
                    return {'Id': 'sha256:' + 'b' * 64}
                row = by_tag[tag]
                return {"Id": self.config_ids[tag] if loaded else row["id"], "Os": "linux",
                        "Architecture": "amd64", "RootFS": {"Layers": [None]}, "Config": {"Labels": {
                            "mice.component": row["component"], "org.opencontainers.image.revision": REVISION,
                        }}}

            def run(*args, **kwargs):
                nonlocal loaded
                calls.append(args)
                if args[:2] == ("docker", "save"):
                    if args[-1] == 'redis:7.4.12-alpine3.22':
                        Path(args[3]).write_bytes(b'redis-image')
                    else:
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
                        "rabbitmq": {"image": "mice-rabbitmq:" + old_revision},
                        "workspace-cache": {"image": "redis:7.4.12-alpine3.22",
                                            "networks": {"workspace-cache": None}}}
            services['web']['networks'] = {'default': None, 'workspace-cache': None}
            services['web']['environment'] = {'MICE_WORKSPACE_REDIS_URL': 'redis://workspace-cache:6379/0'}
            compose = {"services": services, "volumes": {"postgres": {"name": "target-db"}},
                       "networks": {'workspace-cache': {'internal': True}}}
            Path("compose.yaml").write_bytes(encode(compose))
            Path(".env").write_text("# target settings\nTEST_SETTING=original\n")
            seed_name = self.updater['THREAT_SEED']
            spec_name = self.updater['THREAT_SPEC']
            weights = b'local release weights'
            seed = Path('data/trained-models') / seed_name
            seed.parent.mkdir(parents=True)
            seed.write_bytes(weights)
            spec = encode({'sha256': hashlib.sha256(weights).hexdigest(), 'size': len(weights)})

            def capture(*args):
                if args[:2] == ("git", "show"):
                    if args[2].endswith(':' + spec_name):
                        return spec.decode()
                    return "2026.12.09.4" if args[2].startswith(REVISION) else "2026.12.10.1"
                if args == ("git", "rev-parse", "HEAD"):
                    return "a" * 40
                if args[:3] == ("docker", "image", "ls"):
                    return "\n".join(by_tag)  # Existing target tags have classic IDs.
                if args[-4:] == ("ps", "--status", "running", "--services"):
                    return "web\nfrontend\ndb\nrabbitmq"
                if args[-2:] == ('config', '--services'):
                    return 'web\nfrontend\nsemantic\nmigrate\ndb\nrabbitmq\nworkspace-cache'
                self.fail(f"unexpected command: {args}")

            def resolved(base):
                return json.loads(Path(base[base.index("-f") + 1]).read_text())

            Path("update.sh").write_text("old updater")
            Path("install.sh").write_text("old installer")
            Path("VERSION").write_text("2026.12.09.3\n")

            def package_tools(directory, revision, version):
                self.assertEqual(revision, "a" * 40)
                self.assertEqual(version, "2026.12.09.4")
                for name in self.updater["TOOL_FILES"]:
                    target = directory / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if name == spec_name:
                        target.write_bytes(spec)
                    else:
                        target.write_text(version + "\n" if name == "VERSION" else "new " + name)
                return {name: self.updater["digest"](directory / name)
                        for name in self.updater["TOOL_FILES"]}

            verify_saved = self.updater['verify_saved']
            def committed_compose(args):
                self.assertEqual(args, ['git', 'show', 'a' * 40 + ':compose.yaml'])
                release = json.loads(encode(compose))
                for spec in release['services'].values():
                    component = self.updater['component'](spec['image'])
                    if component in self.rows and component not in {'postgres', 'rabbitmq'}:
                        spec['image'] = self.rows[component]['tag']
                for name, component in (('semantic', 'semantic'), ('parser', 'parser')):
                    release['services'][name] = {'image': self.rows[component]['tag'], 'profiles': ['optional']}
                return encode(release)

            with patch('subprocess.check_output', side_effect=committed_compose), patch.dict(self.updater, inspect=inspect, capture=capture, run=run, resolved=resolved,
                            verify_saved=lambda path, rows: ({'redis:7.4.12-alpine3.22': {'sha256:' + 'b' * 64}}
                                if Path(path).name == 'workspace-cache.tar' else verify_saved(path, rows)),
                            package_tools=package_tools,
                            select_build=lambda revision: (REVISION, self.rows),
                            database_identity=lambda *_: ("target-container", "target-db"),
                            check_migration_direction=lambda *_: None, compose_run_local=compose_run_local,
                            health=lambda *_: None):
                self.updater["prepare"](None)
                archive = Path("MICE-update-2026.12.10.1.tar.gz")
                extracted = Path("extracted")
                extracted.mkdir()
                with tarfile.open(str(archive), "r:gz") as outer:
                    self.assertEqual(outer.getnames(), ["update.sh", "update.tar.gz"])
                    for name in outer.getnames():
                        (extracted / name).write_bytes(outer.extractfile(name).read())
                with tarfile.open(str(extracted / "update.tar.gz"), "r:gz") as payload:
                    self.assertEqual(set(payload.getnames()),
                                     self.updater["FILES"] | self.updater["TOOL_FILES"] |
                                     {'compose.yaml', 'workspace-cache.tar', seed_name})
                    self.assertEqual(payload.extractfile(seed_name).read(), weights)
                    self.assertEqual(payload.extractfile("update.sh").read(),
                                     (extracted / "update.sh").read_bytes())
                    manifest = json.load(payload.extractfile("manifest.json"))
                    self.assertEqual(manifest["version"], 5)
                    self.assertEqual(payload.extractfile('compose.yaml').read(),
                                     committed_compose(['git', 'show', 'a' * 40 + ':compose.yaml']))
                    self.assertEqual(manifest["application_version"], "2026.12.09.4")
                    self.assertEqual(manifest["release_version"], "2026.12.10.1")
                    self.assertEqual(manifest["tools_revision"], "a" * 40)
                self.assertTrue(archive.is_file())
                lines = output.getvalue().splitlines()
                self.assertIn(f"2026.12.09.4 · ревизия {REVISION}", lines[0])
                self.assertEqual([line[:5] for line in lines[1:6]], [f"[{i}/5]" for i in range(1, 6)])
                loaded = True  # Simulate the classic store already containing the same tags.
                args = argparse.Namespace(archive=None, directory=None)
                payload_path, target, bootstrap = self.updater["resolve_update"](
                    args, extracted / "update.sh", extracted)
                self.assertEqual(target, Path.cwd())
                self.assertEqual(payload_path, (extracted / "update.tar.gz").resolve())
                original = bootstrap.read_bytes()
                bootstrap.write_bytes(b"wrong bootstrap")
                with self.assertRaisesRegex(ValueError, "update.sh не соответствует"):
                    self.updater["apply"](payload_path, yes=True, bootstrap=bootstrap)
                self.assertFalse(any("stop" in call for call in calls))
                # First preflight failure leaves the live installation untouched.
                with patch.dict(self.updater, check_migration_direction=Mock(side_effect=ValueError('busy semantic.detect'))):
                    with self.assertRaisesRegex(ValueError, 'busy semantic.detect'):
                        self.updater['apply'](payload_path, yes=True)
                self.assertFalse(any('stop' in call for call in calls))
                # Catch a job arriving during shutdown before DDL; resume only
                # original containers and retain the original configuration.
                def late_job(_base, _service, *args, **kwargs):
                    if args[-1] == 'check_update_ready':
                        raise ValueError('late semantic.detect')

                with patch.dict(self.updater, compose_run_local=late_job):
                    with self.assertRaisesRegex(ValueError, 'late semantic.detect'):
                        self.updater['apply'](payload_path, yes=True)
                self.assertTrue(any('start' in call for call in calls))
                self.assertFalse(any('--exit-code-from' in call for call in calls))
                self.assertFalse(Path('.mice-update/in-progress').exists())
                self.assertEqual(Path('update.sh').read_text(), 'old updater')
                self.assertEqual(json.loads(Path('compose.yaml').read_text()), compose)
                calls.clear()
                with contextlib.redirect_stderr(io.StringIO()) as warning:
                    self.updater["apply"](payload_path, yes=True, bootstrap=bootstrap, skip_script_check=True)
                self.assertIn("отключена сверка", warning.getvalue())

            stop = next(i for i, args in enumerate(calls) if "stop" in args)
            migration = next(i for i, args in enumerate(calls) if "--exit-code-from" in args)
            self.assertTrue(any("check-threat-release" in args for args in calls[:stop]))
            self.assertTrue(any("install-threat-release" in args for args in calls[migration + 1:]))
            self.assertTrue(any(args[:2] == ("docker", "load") for args in calls[:stop]))
            self.assertFalse(any(args[-1] in {"db", "rabbitmq"} for args in calls if "stop" in args))
            self.assertEqual(json.loads(Path("compose.yaml").read_text())["services"]["db"], services["db"])
            environment = Path('.env').read_text()
            self.assertTrue(environment.startswith('# target settings\nTEST_SETTING=original\n'))
            self.assertIn('MICE_RUNTIME_REVISION=' + REVISION + '\n', environment)
            self.assertIn('MICE_DB_IMAGE=mice-postgres:' + old_revision + '\n', environment)
            self.assertIn('MICE_RABBITMQ_IMAGE=mice-rabbitmq:' + old_revision + '\n', environment)
            self.assertIn("[7/7] Завершение обновления", output.getvalue())
            self.assertFalse(Path(".mice-update/in-progress").exists())
            self.assertEqual(Path("update.sh").read_text(), "new update.sh")
            self.assertEqual(Path("install.sh").read_text(), "new install.sh")
            self.assertEqual(Path("VERSION").read_text(), "2026.12.09.4\n")
            self.assertTrue(os.access("update.sh", os.X_OK))
            self.assertEqual(Path("scripts/deployment_bundle.py").read_text(),
                             "new scripts/deployment_bundle.py")
            backup, = (p for p in Path(".mice-update").glob("backup-*") if (p / 'database.dump').exists())
            self.assertEqual((backup / "release-tools/update.sh").read_text(), "old updater")
            self.assertEqual((backup / "release-tools/install.sh").read_text(), "old installer")
            os.chdir(previous)

    def test_resolve_update_without_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "mice"
            extracted = target / "incoming"
            extracted.mkdir(parents=True)
            (target / ".env").touch()
            (target / "compose.yaml").touch()
            script = extracted / "update.sh"
            script.touch()
            payload = extracted / "update.tar.gz"
            args = argparse.Namespace(archive=None, directory=None)
            resolve = self.updater["resolve_update"]
            with self.assertRaisesRegex(ValueError, "отсутствует update.tar.gz"):
                resolve(args, script, extracted)
            payload.touch()
            self.assertEqual(resolve(args, script, extracted), (payload, target, script))
            self.assertEqual(resolve(args, script, target), (payload, target, script))
            self.assertEqual(resolve(args, script, root), (payload, target, script))
            other = root / "other-installation"
            other.mkdir()
            (other / ".env").touch()
            (other / "compose.yaml").touch()
            self.assertEqual(resolve(args, script, other), (payload, target, script))
            args.directory = str(target)
            self.assertEqual(resolve(args, script, root), (payload, target, script))
            args.archive = str(payload)
            self.assertEqual(resolve(args, script, root), (payload, target, None))

    def test_launch_from_another_directory_finds_package_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "mice"
            extracted = target / "incoming" / "release"
            extracted.mkdir(parents=True)
            (target / ".env").touch()
            (target / "compose.yaml").touch()
            script = extracted / "update.sh"
            script.write_bytes(SCRIPT.read_bytes())
            with tarfile.open(str(extracted / "update.tar.gz"), "w:gz"):
                pass
            result = subprocess.run(["bash", str(script)], cwd=root, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Неполный архив обновления", result.stderr)
            self.assertTrue((target / ".mice-update" / "lock").exists())
            self.assertFalse((root / ".mice-update").exists())

    def test_yaml_and_dotenv_preserve_target_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            try:
                os.chdir(tmp)
                yaml = b"services:\r\n  web: &web\r\n    image: mice-runtime:${MICE_RUNTIME_REVISION}\r\n"
                dotenv = (b"# Local settings\r\nOTHER='multi-line\r\n"
                          b"MICE_RUNTIME_REVISION=independent text\r\n'\r\n"
                          b"export MICE_RUNTIME_REVISION = 'abcdefabcdef' # local comment\r\n"
                          b"MICE_IMAGE_REVISION=123456abcdef")
                Path("compose.yaml").write_bytes(yaml)
                Path(".env").write_bytes(dotenv)
                cfg, env = self.updater["candidate_files"]({}, self.rows, Path("."))
                self.assertEqual(cfg.read_bytes(), yaml)
                self.assertEqual(env.read_bytes(), dotenv.replace(b"'abcdefabcdef'", b"'" + REVISION.encode() + b"'"))
            finally:
                os.chdir(previous)

    def test_package_tools_use_committed_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with patch.dict(self.updater, subprocess=self.updater["subprocess"]):
                with patch.object(subprocess, "check_output",
                                  side_effect=lambda args: ("committed " + args[2]).encode()) as git:
                    hashes = self.updater["package_tools"](directory, "a" * 40, "2026.12.09.4")
            self.assertEqual(set(hashes), self.updater["TOOL_FILES"])
            self.assertEqual((directory / "VERSION").read_text(), "2026.12.09.4\n")
            self.assertEqual((directory / "update.sh").read_text(), "committed " + "a" * 40 + ":update.sh")
            self.assertEqual(git.call_count, len(hashes) - 1)

    def test_legacy_and_tampered_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images.tar"
            self.write_tar(images)
            manifest = {"version": 1, "revision": REVISION, "images": list(self.rows.values()),
                        "images_sha256": self.updater["digest"](images)}
            def package(name, metadata, extra):
                dest = root / name
                with tarfile.open(str(dest), "w:gz") as archive:
                    archive.add(str(images), arcname="images.tar")
                    for path, content in {"manifest.json": encode(metadata), **extra}.items():
                        member = tarfile.TarInfo(path)
                        member.size = len(content)
                        archive.addfile(member, io.BytesIO(content))
                return dest

            legacy = root / "legacy"
            legacy.mkdir()
            rows, _ = self.updater["unpack"](package("v1.tar.gz", manifest, {}), legacy)
            self.assertEqual(rows, self.rows)
            self.assertEqual(self.updater["tool_targets"](legacy), [])
            files = {name: b"original" for name in self.updater["TOOL_FILES"]}
            files["VERSION"] = b"2026.12.09.4\n"
            metadata = dict(manifest, version=2, application_version="2026.12.09.4",
                            release_version="2026.12.10.1", tools_revision="a" * 40,
                            tools={name: hashlib.sha256(value).hexdigest() for name, value in files.items()})
            for generation in ("PRE_MONITOR_TOOL_FILES", "PREVIOUS_TOOL_FILES", "LEGACY_TOOL_FILES"):
                previous_files = {name: content for name, content in files.items() if name in self.updater[generation]}
                previous_metadata = dict(metadata, tools={name: metadata["tools"][name] for name in previous_files})
                previous = root / generation
                previous.mkdir()
                rows, _ = self.updater["unpack"](package(generation + ".tar.gz", previous_metadata, previous_files), previous)
                self.assertEqual(rows, self.rows)
                self.assertEqual(set(self.updater["tool_targets"](previous)), set(previous_files))
            files["update.sh"] = b"changed"
            tampered = root / "tampered"
            tampered.mkdir()
            with self.assertRaisesRegex(ValueError, "SHA-256.*update.sh"):
                self.updater["unpack"](package("v2.tar.gz", metadata, files), tampered)
            unsafe = root / "unsafe"
            unsafe.mkdir()
            with self.assertRaisesRegex(ValueError, "Недопустимый файл"):
                self.updater["unpack"](package("unsafe.tar.gz", manifest, {"../escape": b"bad"}), unsafe)
            self.assertFalse((root / "escape").exists())

    def test_tool_publish_rolls_back_on_failure_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path.cwd()
            try:
                os.chdir(tmp)
                payload = Path("payload")
                backup = Path("backup")
                backup.mkdir()
                for name in self.updater["TOOL_FILES"]:
                    target = payload / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("new")
                Path("update.sh").write_text("old")
                Path("install.sh").write_text("old installer")
                Path("scripts").symlink_to(payload / "scripts")
                with self.assertRaisesRegex(ValueError, "Небезопасный каталог"):
                    self.updater["tool_targets"](payload)
                Path("scripts").unlink()
                targets = self.updater["tool_targets"](payload)
                existing = self.updater["backup_tools"](targets, backup)
                replace = self.updater["replace_file"]
                def fail_last(source, target, mode):
                    if target == Path("update.sh"):
                        raise OSError("simulated failure")
                    replace(source, target, mode)
                with patch.dict(self.updater, replace_file=fail_last):
                    with self.assertRaisesRegex(OSError, "simulated failure"):
                        self.updater["publish_tools"](payload, targets, backup, existing)
                self.assertEqual(Path("update.sh").read_text(), "old")
                self.assertEqual(Path("install.sh").read_text(), "old installer")
                self.assertFalse(Path("VERSION").exists())
            finally:
                os.chdir(previous)
