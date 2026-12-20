"""Targeted isolated tests; no SMTP, Docker, real data or running MICE required."""

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lab
import runtime


class TestLabTests(unittest.TestCase):
    def test_organization_is_synthetic_and_connected(self):
        org = lab.organization()
        self.assertEqual(len(org["employees"]), 100)
        self.assertEqual(len({p["email"] for p in org["employees"]}), 100)
        self.assertEqual({p["department"] for p in org["employees"]}, set(lab.DEPARTMENTS))
        for person in org["employees"]:
            self.assertTrue(person["email"].endswith(".invalid"))
            self.assertEqual(len(person["peers"]), 2)

    def test_snapshot_redacts_nested_secrets(self):
        value = runtime.sanitize({"rules": [{"config": {"api_key": "secret", "url": "secret", "threshold": 3}}]})
        self.assertNotIn("secret", json.dumps(value))
        self.assertEqual(value["rules"][0]["config"]["threshold"], 3)

    def test_enclosed_mail_has_smtp_line_endings(self):
        import base64
        from email.message import EmailMessage

        message = EmailMessage()
        message.set_content("Test")
        nested = b"Subject: enclosed\r\n\r\n" + b"short line\r\n" * 150
        message.add_attachment(nested, "message", "rfc822", filename="enclosed.eml")
        wire = lab.smtp_bytes(message)
        self.assertNotIn(b"\n", wire.replace(b"\r\n", b""))
        self.assertLessEqual(max(map(len, wire.split(b"\r\n"))), 998)
        self.assertIn(base64.b64encode(nested), wire.replace(b"\r\n", b""))

    def test_pilot_manifest_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            snapshot = {"categories": [{"id": "CONFIDENTIAL", "active": True}], "policies": []}
            plan = {"snapshot_sha256": lab.digest(lab.canonical(snapshot)), "dlp": [
                {"text": "SYNTHETIC CONFIDENTIAL TEST", "categories": ["CONFIDENTIAL"],
                 "incident": False, "policy_ids": []}]}
            lab.write(base / "snapshot.json", snapshot)
            lab.write(base / "plan.json", plan)
            args = argparse.Namespace(snapshot=str(base / "snapshot.json"), plan=str(base / "plan.json"),
                                      output=str(base / "pilot"), seed=42, count=50)
            with patch("attachments.document", return_value=("synthetic.txt", "text/plain", b"SYNTHETIC")):
                lab.generate(args)
                args.output = str(base / "pilot2")
                lab.generate(args)
            manifest = lab.validate(base / "pilot")
            self.assertEqual(manifest, lab.validate(base / "pilot2"))
            self.assertEqual(len(manifest["rows"]), 50)
            self.assertEqual(manifest["distribution"], {"business": 35, "dlp": 7, "spam": 3, "technical": 3, "behavior": 2})
            row = manifest["rows"][0]
            (base / "pilot" / row["file"]).write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                lab.validate(base / "pilot")

    def test_report_metrics_exclude_pending(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            rows = [{"id": f"unit-{i}", "expected": {"categories": expected, "incident": False}}
                    for i, expected in enumerate((["A"], ["A"], [], ["A"]))]
            actual = {"run": "unit", "snapshot_sha256": "sha", "messages": {}}
            for i, categories in enumerate((["A"], [], ["A"], None)):
                actual["messages"][f"lab-unit-{i}@benchmark.invalid"] = {
                    "categories": categories, "incident": False, "message_id": str(i), "stages": []}
            lab.write(directory / "actual.json", actual)
            with patch("lab.validate", return_value={"run": "unit", "snapshot_sha256": "sha", "rows": rows}):
                self.assertTrue(lab.report(argparse.Namespace(directory=directory, actual=directory / "actual.json")))
            result = lab.read(directory / "report.json")
            self.assertEqual(result["categories"]["A"], {"TP": 1, "FP": 1, "FN": 1, "precision": .5, "recall": .5, "f1": .5})
            self.assertEqual(result["counts"]["unprocessed"], 1)

    def test_reject_unapproved_endpoint_before_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = argparse.Namespace(directory=temporary, host="smtp.invalid", port=25, tls="starttls", ca=None,
                                      approve_target="wrong.invalid:25", username=None)
            with patch("lab.validate", return_value={}), patch("smtplib.SMTP") as smtp:
                with self.assertRaises(ValueError):
                    lab.send(args)
                smtp.assert_not_called()

    def test_torn_journal_is_not_discarded(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "delivery.jsonl"
            path.write_text('{"status":"sending"')
            with self.assertRaises(ValueError):
                lab.journal_rows(path)


if __name__ == "__main__":
    unittest.main()