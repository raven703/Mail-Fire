import io
import hashlib
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "update.sh"
NS = {"__name__": "offline_update_test"}
exec(compile(SOURCE.read_text().split("3<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0],
             str(SOURCE), "exec"), NS)


class OfflineUpdateTests(unittest.TestCase):
    def test_up_is_serial_and_offline_without_pull_flag(self):
        commands = []
        def run(*args):
            commands.append(args)
            override = Path(args[args.index("-f") + 1])
            self.assertEqual(json.loads(override.read_text()),
                             {"services": {"migrate": {"pull_policy": "never"}}})
        with patch.dict(NS, resolved=lambda base: {"services": {"migrate": {"image": "local:verified"}}},
                        inspect=lambda image: self.assertEqual(image, "local:verified"), run=run):
            NS["compose_up_local"]([], "migrate", "--force-recreate", "--exit-code-from", "migrate")
        self.assertNotIn("--pull", commands[0])
        self.assertIn("--no-deps", commands[0])
        self.assertEqual(commands[0][-1], "migrate")

    def test_optional_cache_archive_checksum(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = b'verified-local-image-placeholder'
            images = b'application-images-placeholder'
            manifest = {"version": 1, "revision": "123456789abc", "images": list(self.rows().values()),
                        "images_sha256": hashlib.sha256(images).hexdigest(),
                        "workspace_cache": {"image": "verified-redis:local", "id": "sha256:" + "b" * 64,
                                            "sha256": hashlib.sha256(cache).hexdigest()}}
            for corrupted in (False, True):
                archive = root / ('bad.tar.gz' if corrupted else 'good.tar.gz')
                with tarfile.open(archive, 'w:gz') as stream:
                    for name, data in {'manifest.json': json.dumps(manifest).encode(), 'images.tar': images,
                                       'workspace-cache.tar': b'corrupt' if corrupted else cache}.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        stream.addfile(info, io.BytesIO(data))
                dest = root / ('bad' if corrupted else 'good')
                dest.mkdir()
                with patch.dict(NS, verify_saved=lambda *args: {}):
                    if corrupted:
                        with self.assertRaisesRegex(ValueError, 'Redis'):
                            NS['unpack'](archive, dest)
                    else:
                        rows, _ = NS['unpack'](archive, dest)
                        self.assertEqual(set(rows), set(NS['COMPONENTS']))

    def test_cache_service_is_preserved_in_application_update(self):
        rows = self.rows()
        old = {"services": {"workspace-cache": {"image": "verified-redis:local", "mem_limit": 402653184},
                            "web": {"image": "mice-runtime:111111111111"}}}
        new = json.loads(json.dumps(old))
        new["services"]["web"]["image"] = rows["runtime"]["tag"]
        NS["verify_config"](old, new, rows)
        self.assertIn("workspace-cache", NS["PROTECTED"])
        new["services"]["workspace-cache"]["image"] = "redis:latest"
        with self.assertRaises(ValueError):
            NS["verify_config"](old, new, rows)

    def rows(self):
        return NS["check_rows"]([
            {"component": c, "tag": "mice-" + c + ":123456789abc",
             "id": "sha256:" + "a" * 64} for c in NS["COMPONENTS"]])

    def test_cache_addition_preserves_yaml_anchors_comments(self):
        topology = NS['cache_topology']({'image': 'redis:7.4.12-alpine3.22', 'pull_policy': 'never'})
        source = (b'# deployment\nx-common: &common\n  restart: unless-stopped\nservices:\n'
                  b'  web:\n    <<: *common\n    image: mice-runtime:${MICE_RUNTIME_REVISION}\n'
                  b'    environment:\n      SECRET: local # keep\n    networks:\n    - default\n'
                  b'  db:\n    image: postgres:17\nnetworks:\n  default: {}\n')
        result = NS['add_cache_yaml'](source, topology)
        self.assertIn(b'x-common: &common', result)
        self.assertIn(b'    <<: *common', result)
        self.assertIn(b'SECRET: local # keep', result)
        self.assertIn(b'    - workspace-cache\n    - default', result)
        self.assertIn(b'  db:\n    image: postgres:17', result)

    def test_cache_topology_does_not_transfer_source_host_paths(self):
        topology = NS['cache_topology']({'image': 'redis:7.4.12-alpine3.22',
            'volumes': [{'source': '/source/private/path'}], 'networks': {'source': {}}})
        self.assertNotIn('/source/', json.dumps(topology))
        old = {'services': {'web': {'image': 'mice-runtime:111111111111',
                                   'environment': {'SECRET': 'keep'}}}}
        result = NS['add_cache_config'](old, topology)
        self.assertEqual(result['services']['web']['environment']['SECRET'], 'keep')
        self.assertNotIn('workspace-cache', old['services'])
        self.assertEqual(NS['add_cache_config'](result, topology), result)

    def test_cache_yaml_mapping_networks_preserved(self):
        topology = NS['cache_topology']({'image': 'redis:7.4.12-alpine3.22'})
        source = (b'services:\n  web:\n    environment:\n      SECRET: keep\n'
                  b'    networks:\n      default: {}\n      private: {}\n')
        result = NS['add_cache_yaml'](source, topology)
        self.assertIn(b'      workspace-cache: {}\n      default: {}\n      private: {}', result)

    def test_release_archive_requires_verified_compose(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {name: b"tool" for name in NS["TOOL_FILES"]}
            files["VERSION"] = b"2026.12.18.3\n"
            files.update({"images.tar": b"images", "workspace-cache.tar": b"redis",
                          "compose.yaml": b"services: {}\n"})
            sha = lambda data: hashlib.sha256(data).hexdigest()
            manifest = {"version":4, "revision":"123456789abc", "images":list(self.rows().values()),
                        "images_sha256":sha(files["images.tar"]), "application_version":"2026.12.18.3",
                        "release_version":"2026.12.18.3","tools_revision":"a"*40,
                        "tools":{name:sha(files[name]) for name in NS["TOOL_FILES"]},
                        "workspace_cache":{"image":"redis:7.4.12-alpine3.22","id":"sha256:"+"b"*64,
                                           "sha256":sha(files["workspace-cache.tar"])},
                        "compose_sha256":sha(files["compose.yaml"])}
            files["manifest.json"] = json.dumps(manifest).encode()
            for variant in ("valid", "missing", "corrupt"):
                archive = root / (variant + ".tar.gz")
                with tarfile.open(archive, "w:gz") as stream:
                    for name, data in files.items():
                        if name == "compose.yaml" and variant == "missing":
                            continue
                        if name == "compose.yaml" and variant == "corrupt":
                            data = b"changed"
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        stream.addfile(info, io.BytesIO(data))
                dest = root / variant
                dest.mkdir()
                with patch.dict(NS, verify_saved=lambda *args: {}):
                    if variant == "valid":
                        NS["unpack"](archive, dest)
                        self.assertEqual((dest / "compose.yaml").read_bytes(), files["compose.yaml"])
                    else:
                        with self.assertRaisesRegex(ValueError, "compose.yaml"):
                            NS["unpack"](archive, dest)

    def test_release_archive_verifies_required_threat_weights(self):
        seed, spec = NS["THREAT_SEED"], NS["THREAT_SPEC"]
        sha = lambda data: hashlib.sha256(data).hexdigest()
        files = {name: b"tool" for name in NS["TOOL_FILES"]}
        files.update({"VERSION": b"2026.12.25.3\n", "images.tar": b"images",
                      "workspace-cache.tar": b"redis", "compose.yaml": b"services: {}\n",
                      seed: b"weights"})
        files[spec] = json.dumps({"sha256": sha(files[seed]), "size": len(files[seed])}).encode()
        files["manifest.json"] = json.dumps({
            "version": 5, "revision": "123456789abc", "images": list(self.rows().values()),
            "images_sha256": sha(files["images.tar"]), "application_version": "2026.12.25.3",
            "release_version": "2026.12.25.3", "tools_revision": "a" * 40,
            "tools": {name: sha(files[name]) for name in NS["TOOL_FILES"]},
            "workspace_cache": {"image": "redis:7.4.12-alpine3.22", "id": "sha256:" + "b" * 64,
                                "sha256": sha(files["workspace-cache.tar"])},
            "compose_sha256": sha(files["compose.yaml"]), "threat_seed_sha256": sha(files[seed]),
        }).encode()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for variant in ("valid", "missing", "corrupt"):
                archive = root / (variant + ".tar.gz")
                with tarfile.open(archive, "w:gz") as stream:
                    for name, data in files.items():
                        if name == seed and variant == "missing":
                            continue
                        if name == seed and variant == "corrupt":
                            data = b"changed"
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        stream.addfile(info, io.BytesIO(data))
                dest = root / variant
                dest.mkdir()
                with patch.dict(NS, verify_saved=lambda *args: {}):
                    if variant == "valid":
                        NS["unpack"](archive, dest)
                        self.assertEqual((dest / seed).read_bytes(), files[seed])
                    else:
                        with self.assertRaisesRegex(ValueError, "THREAT"):
                            NS["unpack"](archive, dest)

    def test_release_candidate_uses_shipped_template_target_env_and_old_infra(self):
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            os.chdir(temp)
            try:
                payload = Path("payload")
                payload.mkdir()
                old = {"services":{"db":{"image":"mice-postgres:111111111111"},
                                   "rabbitmq":{"image":"mice-rabbitmq:222222222222"},
                                   "converter":{"image":"mice-converter:333333333333"}}}
                Path("compose.yaml").write_text(json.dumps(old))
                Path(".env").write_text("MICE_DB_PASSWORD='local'\nMICE_ANALYSIS_MEMORY=4g\n")
                Path("compose.override.yaml").write_text("services: {}\n")
                template = b"services:\n  semantic:\n    networks: [default, parsing]\n"
                (payload / "compose.yaml").write_bytes(template)
                cfg, env = NS["candidate_files"](old, self.rows(), payload, True)
                self.assertEqual(cfg.read_bytes(), template)
                self.assertIn("MICE_DB_PASSWORD='local'\n", env.read_text())
                self.assertIn("MICE_ANALYSIS_MEMORY=4g\n", env.read_text())
                self.assertIn("MICE_DB_IMAGE=mice-postgres:111111111111\n", env.read_text())
                self.assertIn("MICE_RABBITMQ_IMAGE=mice-rabbitmq:222222222222\n", env.read_text())
                self.assertIn("MICE_CONVERTER_IMAGE=mice-converter:333333333333\n", env.read_text())
                self.assertEqual(Path("compose.override.yaml").read_text(), "services: {}\n")
                self.assertEqual(json.loads(Path("compose.yaml").read_text()), old)
            finally:
                os.chdir(previous)

    def test_release_config_allows_network_and_service_updates_but_protects_data(self):
        rows = self.rows()
        cache = {"image":"redis:7.4.12-alpine3.22"}
        old = {"name":"mice","services":{
            "db":{"image":"mice-postgres:111111111111",
                  "volumes":[{"type":"volume","source":"postgres","target":"/var/lib/postgresql/data"}]},
            "rabbitmq":{"image":"mice-rabbitmq:111111111111"},
            "semantic":{"image":"mice-semantic:111111111111","networks":{"default":None}}},
            "volumes":{"postgres":{"name":"mice_postgres"}}}
        new = json.loads(json.dumps(old))
        for service, c in (("semantic","semantic"),("parser","parser"),("web","runtime"),
                           ("migrate","runtime"),("frontend","nginx")):
            new["services"][service] = {"image":rows[c]["tag"]}
        new["services"]["semantic"]["networks"] = {"default":None,"parsing":None}
        new["services"]["workspace-cache"] = {"image":cache["image"],"networks":{"workspace-cache":None}}
        new["networks"] = {"workspace-cache":{"internal":True},"parsing":{"internal":True}}
        NS["verify_release_config"](old, new, rows, cache)
        with patch.dict(NS, capture=lambda *args: "db\nrabbitmq\nsemantic\nparser\nweb\nfrontend\nmigrate\nworkspace-cache"):
            self.assertEqual(NS["release_services"]([],new,{"semantic"}), {"semantic","parser","web","frontend"})
        changed = json.loads(json.dumps(new))
        changed["volumes"]["postgres"]["name"] = "other"
        with self.assertRaisesRegex(ValueError,"том"):
            NS["verify_release_config"](old, changed, rows, cache)
        changed = json.loads(json.dumps(new))
        changed["services"]["db"]["image"] = "different"
        with self.assertRaisesRegex(ValueError,"защищённый"):
            NS["verify_release_config"](old, changed, rows, cache)

    def test_incomplete_images(self):
        with self.assertRaises(ValueError):
            NS["check_rows"]([])

    def test_duplicate_component(self):
        rows = list(self.rows().values())
        rows[-1] = rows[0]
        with self.assertRaises(ValueError):
            NS["check_rows"](rows)

    def test_preserve_target_config(self):
        rows = self.rows()
        old = {"services": {
            "web": {"image": "mice-runtime:111111111111",
                    "environment": {"MICE_DB_PASSWORD": "target-secret"}},
            "db": {"image": "mice-postgres:111111111111",
                   "volumes": ["postgres:/var/lib/postgresql/data"]}},
            "volumes": {"postgres": {"name": "target_postgres"}}}
        new = json.loads(json.dumps(old))
        new["services"]["web"]["image"] = rows["runtime"]["tag"]
        NS["verify_config"](old, new, rows)
        new["services"]["web"]["environment"]["MICE_DB_PASSWORD"] = "source-secret"
        with self.assertRaises(ValueError):
            NS["verify_config"](old, new, rows)

    def test_candidate_retains_secrets_and_non_image_settings(self):
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            os.chdir(temp)
            try:
                old = {"services": {"web": {"image": "mice-runtime:111111111111",
                                           "ports": ["127.0.0.1:8080:8000"]}}}
                Path("compose.yaml").write_text(json.dumps(old))
                Path(".env").write_text("MICE_DB_PASSWORD='local'\nMICE_RUNTIME_REVISION=111111111111\n")
                cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                self.assertEqual(json.loads(cfg.read_text())["services"]["web"]["ports"],
                                 old["services"]["web"]["ports"])
                self.assertIn("MICE_DB_PASSWORD='local'\n", env.read_text())
                self.assertEqual(json.loads(cfg.read_text())["services"]["web"]["image"], self.rows()["runtime"]["tag"])
                self.assertEqual(env.read_bytes(), Path(".env").read_bytes())
                self.assertIn("MICE_RUNTIME_REVISION=111111111111\n", env.read_text())
                self.assertEqual(env.read_text().count("MICE_RUNTIME_REVISION="), 1)
            finally:
                os.chdir(str(previous))

    def test_activate_required_visual_worker_on_legacy_profile(self):
        previous = Path.cwd()
        old = {"services": {
            "web": {"image": "mice-runtime:111111111111"},
            "semantic": {"image": "mice-semantic:111111111111", "profiles": ["semantic"]}}}
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            os.chdir(temp)
            try:
                Path("compose.yaml").write_text(json.dumps(old))
                Path(".env").write_text("COMPOSE_PROFILES=smtp\nMICE_SEMANTIC_INFERENCE_ENABLED=false\n")
                def capture_profiles(*args):
                    self.assertNotIn("--environment", args)
                    self.assertEqual(args[-3:], ("config", "--format", "json"))
                    probe = json.loads(Path(args[args.index("-f") + 1]).read_text())
                    self.assertEqual(probe["services"]["profile-probe"]["environment"],
                                     {"MICE_PROFILE_PROBE": "${COMPOSE_PROFILES:-}"})
                    return json.dumps({"services": {"profile-probe": {
                        "environment": {"MICE_PROFILE_PROBE": "smtp"}}}})
                with patch.dict(NS, {"capture": capture_profiles}):
                    cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                self.assertIn("COMPOSE_PROFILES=smtp,semantic\n", env.read_text())
                self.assertIn("MICE_SEMANTIC_INFERENCE_ENABLED=false\n", env.read_text())
                NS["verify_config"](old, json.loads(cfg.read_text()), self.rows())
                self.assertIn("COMPOSE_PROFILES=smtp\n", Path(".env").read_text())
            finally:
                os.chdir(str(previous))

    def test_migrate_legacy_detector_flags_json_preserves_effective_config(self):
        key = "MICE_SEMANTIC_INFERENCE_ENABLED"
        other = "MICE_HORIZON_INFERENCE_ENABLED"
        old = {"services": {
            "web": {"image": "mice-runtime:111111111111", "environment": {
                key: "true", other: "false", "MICE_DB_PASSWORD": "target-secret"}},
            "semantic": {"image": "mice-semantic:111111111111",
                         "environment": {key: "true", other: "false"}}}}
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            os.chdir(temp)
            try:
                Path("compose.yaml").write_text(json.dumps(old))
                # Stale dotenv must not disable the running detector during an update.
                original = b"# keep\nMICE_SEMANTIC_INFERENCE_ENABLED='false' # local\nMICE_DB_PASSWORD='target-secret'\n"
                Path(".env").write_bytes(original)
                cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                candidate = json.loads(cfg.read_text())
                for spec in candidate["services"].values():
                    self.assertEqual(spec["environment"][key], "${" + key + ":-false}")
                    self.assertEqual(spec["environment"][other], "${" + other + ":-false}")
                    # Emulate only the two approved interpolations for the config proof.
                    spec["environment"][key] = "true"
                    spec["environment"][other] = "false"
                NS["verify_config"](old, candidate, self.rows())
                self.assertIn(b"MICE_SEMANTIC_INFERENCE_ENABLED='true' # local", env.read_bytes())
                self.assertIn(b"MICE_HORIZON_INFERENCE_ENABLED=false\n", env.read_bytes())
                self.assertIn(b"MICE_DB_PASSWORD='target-secret'\n", env.read_bytes())
                self.assertEqual(Path(".env").read_bytes(), original)
                self.assertEqual(json.loads(Path("compose.yaml").read_text()), old)
                # Subsequent update must not reset an already parameterized setting.
                Path("compose.yaml").write_bytes(cfg.read_bytes())
                Path(".env").write_bytes(env.read_bytes())
                again, again_env = NS["candidate_files"](candidate, self.rows(), Path(temp))
                self.assertEqual(again.read_bytes(), Path("compose.yaml").read_bytes())
                self.assertEqual(again_env.read_bytes(), Path(".env").read_bytes())
            finally:
                os.chdir(str(previous))

    def test_migrate_literal_yaml_without_rewriting_unrelated_fields(self):
        source = (b"services:\n  web:\n    image: mice-runtime:${MICE_RUNTIME_REVISION}\n"
                  b"    environment:\n      MICE_SEMANTIC_INFERENCE_ENABLED: false # keep\n"
                  b"      OTHER: unchanged\n")
        expected = source.replace(b": false # keep", b': "${MICE_SEMANTIC_INFERENCE_ENABLED:-false}" # keep')
        old = {"services": {"web": {"image": "mice-runtime:111111111111",
                                    "environment": {"MICE_SEMANTIC_INFERENCE_ENABLED": "false"}}}}
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            os.chdir(temp)
            try:
                Path("compose.yaml").write_bytes(source)
                Path(".env").write_bytes(b"MICE_RUNTIME_REVISION=111111111111\n")
                cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                self.assertEqual(cfg.read_bytes(), expected)
                self.assertIn(b"MICE_SEMANTIC_INFERENCE_ENABLED=false\n", env.read_bytes())
                self.assertIn(b"MICE_RUNTIME_REVISION=123456789abc\n", env.read_bytes())
                self.assertEqual(Path("compose.yaml").read_bytes(), source)
                Path("compose.override.yaml").write_text("services:\n  web:\n    environment:\n      MICE_SEMANTIC_INFERENCE_ENABLED: false\n")
                cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                self.assertEqual(cfg.read_bytes(), source)
                self.assertNotIn(b"MICE_SEMANTIC_INFERENCE_ENABLED=", env.read_bytes())
            finally:
                os.chdir(str(previous))

    def test_candidate_updates_referenced_revision_without_rewriting_yaml(self):
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            os.chdir(temp)
            try:
                source = b"services:\n  web:\n    image: mice-runtime:${MICE_RUNTIME_REVISION}\n"
                original_env = b"MICE_DB_PASSWORD='local'\nMICE_RUNTIME_REVISION='111111111111' # keep\n"
                Path("compose.yaml").write_bytes(source)
                Path(".env").write_bytes(original_env)
                old = {"services": {"web": {"image": "mice-runtime:111111111111"}}}
                cfg, env = NS["candidate_files"](old, self.rows(), Path(temp))
                self.assertEqual(cfg.read_bytes(), source)
                self.assertEqual(env.read_bytes(), original_env.replace(b"111111111111", b"123456789abc"))
                self.assertEqual(Path(".env").read_bytes(), original_env)
            finally:
                os.chdir(str(previous))

    def test_reject_archive_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "bad.tar.gz"
            with tarfile.open(str(archive), "w:gz") as tar:
                member = tarfile.TarInfo("../outside")
                member.size = 1
                tar.addfile(member, io.BytesIO(b"x"))
            with self.assertRaises(ValueError):
                NS["unpack"](archive, root)

    def test_reject_archive_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "bad.tar.gz"
            with tarfile.open(str(archive), "w:gz") as tar:
                member = tarfile.TarInfo("images.tar")
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
                tar.addfile(member)
            with self.assertRaises(ValueError):
                NS["unpack"](archive, root)


    def test_database_identity_rejects_wrong_volume(self):
        old = {"volumes": {"postgres": {"name": "target_postgres"}}}
        state = [{"Id": "db-container", "Mounts": [
            {"Type": "volume", "Name": "other_postgres",
             "Destination": "/var/lib/postgresql/data"}]}]
        with patch.dict(NS, {"capture": lambda *args: (
                "db-container" if "ps" in args else json.dumps(state))}):
            with self.assertRaises(ValueError):
                NS["database_identity"](["docker", "compose"], old)
            state[0]["Mounts"][0]["Name"] = "target_postgres"
            self.assertEqual(NS["database_identity"](["docker", "compose"], old),
                             ("db-container", "target_postgres"))

    def test_apply_preserves_config_and_stops_before_dump(self):
        self.exercise_apply(False)

    def test_failed_migration_retains_backup_and_blocks_restart(self):
        self.exercise_apply(True)

    def exercise_apply(self, fail):
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            os.chdir(temp)
            try:
                root = Path(temp)
                rows = self.rows()
                old = {"services": {
                    "web": {"image": "mice-runtime:111111111111"},
                    "migrate": {"image": "mice-runtime:111111111111"},
                    "frontend": {"image": "mice-nginx:111111111111",
                                 "depends_on": {"web": {}}},
                    "db": {"image": "mice-postgres:111111111111"},
                    "rabbitmq": {"image": "mice-rabbitmq:111111111111"}},
                    "volumes": {"postgres": {"name": "target_postgres"}}}
                Path("compose.yaml").write_text(json.dumps(old))
                Path(".env").write_text("MICE_DB_PASSWORD='local'\n")
                commands = []
                started = []
                identities = {r["tag"]: {r["id"]} for r in rows.values()}
                def fake_capture(*args):
                    if "ls" in args:
                        return ""
                    if "ps" in args:
                        return "db\nrabbitmq\nweb\nfrontend"
                    raise AssertionError(args)
                def fake_resolved(base):
                    path = base[base.index("-f") + 1]
                    return json.loads(Path(path).read_text())
                def fake_run(*args, **kwargs):
                    commands.append(args)
                    if "pg_dump" in " ".join(str(a) for a in args):
                        kwargs["stdout"].write(b"fake-dump")
                    if "--exit-code-from" in args and fail:
                        raise ValueError("migration failed")
                def fake_unpack(package, directory):
                    (directory / 'manifest.json').write_text('{}')
                    return rows, identities
                with patch.dict(NS, {
                        "unpack": fake_unpack, "capture": fake_capture,
                        "resolved": fake_resolved, "run": fake_run,
                        "verify_image": lambda row, accepted: self.assertEqual(accepted, identities[row["tag"]]),
                        "inspect": lambda tag: self.assertEqual(tag, rows["runtime"]["tag"]),
                        "database_identity": lambda *args: ("db-id", "target_postgres"),
                        "check_migration_direction": lambda *args: None,
                        "health": lambda base, name: started.append(name)}):
                    if fail:
                        with self.assertRaisesRegex(ValueError, "migration failed"):
                            NS["apply"](root / "unused.tar.gz", True)
                    else:
                        NS["apply"](root / "unused.tar.gz", True)
                backup = next((root / ".mice-update").glob("backup-*"))
                self.assertEqual((backup / "database.dump").read_bytes(), b"fake-dump")
                stop_indices = [i for i, cmd in enumerate(commands) if "stop" in cmd]
                dump_index = next(i for i, cmd in enumerate(commands)
                                  if "pg_dump" in " ".join(str(a) for a in cmd))
                migration_index = next(i for i, cmd in enumerate(commands)
                                       if "--exit-code-from" in cmd)
                restore_index = next(i for i, cmd in enumerate(commands) if "pg_restore" in cmd)
                self.assertTrue(stop_indices and max(stop_indices) < dump_index < restore_index < migration_index)
                self.assertEqual(any("--check" in cmd for cmd in commands), not fail)
                self.assertTrue(all(cmd[-1] not in ("db", "rabbitmq", "converter")
                                    for cmd in commands if "stop" in cmd))
                self.assertIn("MICE_DB_PASSWORD='local'\n", Path(".env").read_text())
                self.assertEqual((root / ".mice-update/in-progress").exists(), fail)
                if fail:
                    self.assertEqual(started, [])
                    self.assertEqual(json.loads(Path("compose.yaml").read_text()), old)
                else:
                    self.assertEqual(started, ["web", "frontend"])
                    NS["verify_config"](old, json.loads(Path("compose.yaml").read_text()), rows)
            finally:
                os.chdir(str(previous))


if __name__ == "__main__":
    unittest.main()
