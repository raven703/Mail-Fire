import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from pipeline.mail_exclusions import KEY, ScopeChanged, analysis_configuration, choose, trusted_peers

RAW = (b"From: Monitoring <zabbix@example.org>\r\n"
       b"To: operator@example.org\r\nSubject: Monitoring fixture\r\n\r\nOK\r\n")
ENVELOPE = {"peer": "192.0.2.10", "mail_from": "zabbix@example.org",
            "rcpt_tos": ["operator@example.org"]}
SENDER = {"id": "test-sender", "role": "sender", "kind": "address",
          "target": "zabbix@example.org", "enabled": True}
RECIPIENT = {"id": "test-recipient", "role": "recipient", "kind": "address",
             "target": "operator@example.org", "enabled": True}


class ExclusionUnitTests(SimpleTestCase):
    def match(self, rules, *, raw=RAW, source="smtp", envelope=ENVELOPE):
        return choose(raw, source, envelope, rules, trusted_peers("192.0.2.10"))

    def test_exact_verified_addresses_only(self):
        self.assertEqual(self.match([SENDER])["rules"][0]["id"], "test-sender")
        self.assertEqual(self.match([RECIPIENT])["rules"][0]["id"], "test-recipient")
        self.assertFalse(self.match([SENDER], source="upload"))
        self.assertFalse(self.match([SENDER], envelope={**ENVELOPE, "peer": "192.0.2.11"}))
        self.assertFalse(self.match([SENDER], envelope={**ENVELOPE, "mail_from": "else@example.org"}))
        self.assertFalse(self.match([{**SENDER, "enabled": False}]))
        self.assertFalse(trusted_peers("192.0.2.0/24"))
        self.assertFalse(self.match([SENDER], raw=b"From: other@example.org\n" + RAW))

    def test_recipient_does_not_match_bcc_capture_or_additional_recipient(self):
        self.assertFalse(self.match([RECIPIENT], envelope={**ENVELOPE, "rcpt_tos": ["archive@example.org"]}))
        raw = RAW.replace(b"To: operator@example.org", b"To: operator@example.org, other@example.org")
        self.assertFalse(self.match([RECIPIENT], raw=raw, envelope={
            **ENVELOPE, "rcpt_tos": ["operator@example.org", "other@example.org"],
        }))

    def test_domain_does_not_include_subdomains(self):
        rule = {**SENDER, "kind": "domain", "target": "example.org"}
        self.assertTrue(self.match([rule]))
        self.assertFalse(self.match([rule], raw=RAW.replace(b"zabbix@example.org", b"zabbix@sub.example.org"),
                                   envelope={**ENVELOPE, "mail_from": "zabbix@sub.example.org"}))

    @override_settings(MICE_CLAMAV_HOST="clam-test")
    def test_restricted_config_keeps_protection_and_no_optional_detectors(self):
        with patch("records.models.Setting.objects.filter") as settings_row:
            settings_row.return_value.values_list.return_value.first.return_value = {"prompt": True}
            scope = self.match([SENDER])
            cfg, applied = analysis_configuration(scope, lambda: self.fail("loaded full config"))
            self.assertEqual(applied, scope)
            self.assertEqual({name for name, enabled in cfg["settings"]["detectors"].items() if enabled},
                             {"antivirus", "prompt", "static_files"})
            self.assertEqual((cfg["groups"], cfg["references"]), ([], []))
            settings_row.return_value.values_list.return_value.first.return_value = {"prompt": False}
            self.assertEqual(analysis_configuration(scope, lambda: {"full": True}), ({"full": True}, {}))

    def test_status_never_masks_pending_or_security_failure(self):
        from records.dlp_completeness import classify_cycle
        evaluation = {"job_id": "one", "decisions_present": True, "incomplete": False}
        diagnostics = {k: [] for k in ("errors", "scope", "review", "quality", "unknown")}
        data = {"restricted_mail": True, "analysis__execution_diagnostics": diagnostics}
        self.assertEqual(classify_cycle("ANALYZED", data, [], None, evaluation)["state"], "EXCLUDED")
        self.assertEqual(classify_cycle("ANALYZED", data, [], {"status": "RUNNING"}, None)["state"], "PROCESSING")
        diagnostics["errors"] = ["terminal_failure"]
        self.assertEqual(classify_cycle("PARTIAL", data, [], None, evaluation)["state"], "FAILED")

    def test_all_related_templates_compile(self):
        from django.template.loader import get_template
        for path in ("mail_exclusions", "mail_exclusions_select", "_message_results",
                     "_message_status_badge", "_message_card_notices", "settings_base",
                     "messages", "_message_toolbar_actions"):
            with self.subTest(path=path):
                get_template("records/" + path + ".html")


@override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=True, MICE_CLAMAV_HOST="clam-test",
                   MICE_MAIL_EXCLUSION_TRUSTED_PEERS="192.0.2.10")
class ExclusionPipelineTests(TestCase):
    def setUp(self):
        from records.models import Setting
        Setting.objects.update_or_create(pk=KEY, defaults={"value": [SENDER]})
        Setting.objects.update_or_create(pk="detectors", defaults={"value": {}})

    def test_durable_ingest_keeps_original_and_schedules_security_policy(self):
        from pipeline.analysis import analyze
        from pipeline.ingestion import accept
        from pipeline.models import WorkItem
        from pipeline.services import claim
        from records.models import Message

        record = accept(RAW, "smtp", "restricted-one", "fixture", ENVELOPE)
        job = claim(WorkItem.objects.get(payload__message_id=record.message_id).pk, "test")
        remote_result = {"parsed": {"subject": "Monitoring fixture", "sender": "zabbix@example.org",
                                   "recipients": ["operator@example.org"], "headers": {}, "text": "OK"},
                         "attachments": [], "text": "OK",
                         "evidence": {"findings": [], "version": "test", "engine_errors": [],
                                      "skipped_checks": []}}
        with patch("pipeline.analysis.call", return_value=remote_result) as parser, patch(
            "app.antivirus.scan", return_value={"status": "OK", "findings": []}
        ) as scan:
            analyze(job)
        config = json.loads(parser.call_args.args[1])["configuration"]
        self.assertTrue(config["settings"]["detectors"]["prompt"])
        self.assertFalse(config["settings"]["detectors"]["pii"])
        scan.assert_called_once()
        message = Message.objects.get(pk=record.message_id)
        self.assertEqual(bytes(message.original_sha_ref.data), RAW)
        self.assertEqual(message.content.analysis["mail_exclusion"]["rules"][0]["id"], SENDER["id"])
        self.assertEqual(set(WorkItem.objects.filter(payload__message_id=message.pk).values_list("kind", flat=True)),
                         {"analysis.analyze", "policy.evaluate"})
        accept(RAW, "upload", "ordinary-one", "fixture")
        message.refresh_from_db()
        self.assertEqual((message.status, message.mail_exclusion), ("PENDING", {}))
        self.assertTrue(WorkItem.objects.filter(payload__message_id=message.pk, payload__reanalysis=True).exists())

    def test_untrusted_duplicate_during_analysis_invalidates_restricted_result(self):
        from pipeline.analysis import analyze
        from pipeline.ingestion import accept
        from pipeline.models import WorkItem
        from pipeline.services import claim
        from records.models import Message

        record = accept(RAW, "smtp", "restricted-running", "fixture", ENVELOPE)
        job = claim(WorkItem.objects.get(payload__message_id=record.message_id).pk, "test")
        def respond(*_):
            accept(RAW, "upload", "ordinary-running", "fixture")
            return {"parsed": {"subject": "", "sender": "", "recipients": [], "headers": {}, "text": "OK"},
                    "attachments": [], "text": "OK", "evidence": {"findings": [], "version": "test",
                    "engine_errors": [], "skipped_checks": []}}
        with patch("pipeline.analysis.call", side_effect=respond), patch(
            "app.antivirus.scan", return_value={"status": "OK", "findings": []}
        ), self.assertRaises(ScopeChanged):
            analyze(job)
        message = Message.objects.get(pk=record.message_id)
        self.assertFalse(message.mail_exclusion)
        self.assertIsNone(message.content_id)
