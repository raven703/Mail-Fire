import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "update.sh"
NS = {"__name__": "offline_update_test"}
exec(compile(SOURCE.read_text().split("3<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0],
             str(SOURCE), "exec"), NS)


class OfflineUpdateTests(unittest.TestCase):
    def rows(self):
        return NS["check_rows"]([
            {"component": c, "tag": "mice-" + c + ":123456789abc",
             "id": "sha256:" + "a" * 64} for c in NS["COMPONENTS"]])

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


if __name__ == "__main__":
    unittest.main()
