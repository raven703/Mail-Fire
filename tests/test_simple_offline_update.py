import io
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
    def rows(self):
        return NS["check_rows"]([
            {"component": c, "tag": "mice-" + c + ":123456789abc",
             "id": "sha256:" + "a" * 64} for c in NS["COMPONENTS"]])

    def test_version_order(self):
        self.assertLess(NS["version_key"]("2026.12.08.9"), NS["version_key"]("2026.12.08.10"))
        with self.assertRaises(ValueError):
            NS["version_key"]("2026.02.30.1")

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
                self.assertIn("MICE_RUNTIME_REVISION=123456789abc\n", env.read_text())
                self.assertEqual(env.read_text().count("MICE_RUNTIME_REVISION="), 1)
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
                def fake_capture(*args):
                    if "exec" in args and "cat" in args:
                        return "2026.12.08.1"
                    if "exec" in args and "python" in args:
                        return ""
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
                with patch.dict(NS, {
                        "unpack": lambda *args: (rows, "2026.12.08.1"), "capture": fake_capture,
                        "image_version": lambda *args: "2026.12.08.1",
                        "resolved": fake_resolved, "run": fake_run,
                        "verify_image": lambda *args: None,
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
                self.assertTrue(stop_indices and max(stop_indices) < dump_index < migration_index)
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
