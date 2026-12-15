import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from identity.models import User
from records.models import Setting
from records.performance import PerformanceForm


VALUES = {
    "MICE_UNIFIED_ANALYSIS_ENABLED": "on", "MICE_ANALYSIS_CONCURRENCY": "2",
    "MICE_PARSER_CONCURRENCY": "2", "MICE_SANDBOX_ADDRESS_LIMIT_MIB": "1024",
    "MICE_PARSER_MEMORY": "3072", "MICE_PARSER_CPUS": "2",
    "MICE_ANALYSIS_MEMORY": "1024", "MICE_ANALYSIS_CPUS": "1",
}


class PerformanceFormTests(SimpleTestCase):
    def test_valid_and_unsafe_configuration(self):
        self.assertTrue(PerformanceForm(VALUES).is_valid())
        self.assertFalse(PerformanceForm({**VALUES, "MICE_PARSER_CONCURRENCY": "3"}).is_valid())
        self.assertFalse(PerformanceForm({**VALUES, "MICE_ANALYSIS_CONCURRENCY": "3"}).is_valid())


    def test_configurable_memory_budget_and_host_limits(self):
        values = {**VALUES, "MICE_ANALYSIS_CONCURRENCY": "5", "MICE_PARSER_CONCURRENCY": "5",
                  "MICE_SANDBOX_ADDRESS_LIMIT_MIB": "4096", "MICE_PARSER_MEMORY": "21504",
                  "MICE_PARSER_CPUS": "5", "MICE_ANALYSIS_MEMORY": "4096", "MICE_ANALYSIS_CPUS": "5"}
        host = {"memory_mib": 30720, "cpus": 16}
        self.assertTrue(PerformanceForm(values, host=host).is_valid())
        self.assertFalse(PerformanceForm({**values, "MICE_PARSER_MEMORY": "21503"}, host=host).is_valid())
        self.assertFalse(PerformanceForm(values, host={**host, "memory_mib": 24576}).is_valid())
        self.assertFalse(PerformanceForm(values, host={**host, "cpus": 4}).is_valid())
        self.assertFalse(PerformanceForm({**values, "MICE_SANDBOX_ADDRESS_LIMIT_MIB": "8193"}).is_valid())

    def test_preserve_memory_units_and_cpu_quota(self):
        from records.performance import memory_mib, env_text
        self.assertEqual(memory_mib("4g", 1024), 4096)
        self.assertEqual(memory_mib("4294967296", 1024), 4096)
        values = PerformanceForm({**VALUES, "MICE_PARSER_CPUS": "2.5"})
        self.assertTrue(values.is_valid())
        self.assertIn("MICE_PARSER_MEMORY=3072m", env_text(values.cleaned_data))
        self.assertIn("MICE_PARSER_CPUS=2.5", env_text(values.cleaned_data))

    def test_five_slots_and_invalid_cpu(self):
        for memory in (2048, 4096):
            values = {**VALUES, "MICE_ANALYSIS_CONCURRENCY": "5", "MICE_PARSER_CONCURRENCY": "5",
                      "MICE_SANDBOX_ADDRESS_LIMIT_MIB": str(memory),
                      "MICE_PARSER_MEMORY": str(5 * memory + 1024)}
            self.assertTrue(PerformanceForm(values).is_valid())
            self.assertFalse(PerformanceForm({**values, "MICE_PARSER_MEMORY": str(5 * memory + 1023)}).is_valid())
        for cpu in ("0", "0.249", "64.01", "nan", "inf", "1.001"):
            self.assertFalse(PerformanceForm({**VALUES, "MICE_PARSER_CPUS": cpu}).is_valid())

    def test_optional_container_resources(self):
        from records.performance import env_text
        legacy = PerformanceForm(VALUES)
        self.assertTrue(legacy.is_valid())
        self.assertNotIn("MICE_NEURAL_CPUS", legacy.cleaned_data)
        selected = PerformanceForm({**VALUES, "MICE_NEURAL_MEMORY": "5120", "MICE_NEURAL_CPUS": "4"})
        self.assertTrue(selected.is_valid())
        self.assertIn("MICE_NEURAL_MEMORY=5120m", env_text(selected.cleaned_data))
        self.assertFalse(PerformanceForm({**VALUES, "MICE_NEURAL_CPUS": "4"}).is_valid())
        self.assertFalse(PerformanceForm({**VALUES, "MICE_NEURAL_MEMORY": "5120",
            "MICE_NEURAL_CPUS": "9"}, host={"memory_mib": 30720, "cpus": 8}).is_valid())

    def test_parallelism_settings(self):
        for key, value in (("MICE_NEURAL_CONCURRENCY", "2"),
                           ("MICE_NEURAL_THREADS", "0"),
                           ("MICE_NEURAL_INTEROP_THREADS", "1"),
                           ("MICE_OCR_PARSER_CONCURRENCY", "2"),
                           ("MICE_SURYA_CONCURRENCY", "1"),
                           ("MICE_SURYA_GATEWAY_CONCURRENCY", "3"),
                           ("MICE_OCR_QUEUE_SIZE", "10"),
                           ("MICE_OCR_SLOT_WAIT_SECONDS", "30")):
            form = PerformanceForm({**VALUES, key: value})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data[key], int(value))
        self.assertFalse(PerformanceForm({**VALUES, "MICE_NEURAL_CONCURRENCY": "5"}).is_valid())
        self.assertFalse(PerformanceForm({**VALUES, "MICE_OCR_SLOT_WAIT_SECONDS": "31"}).is_valid())

    def test_ocr_parser_extended_parallelism(self):
        for value in (5, 6, 8, 32):
            form = PerformanceForm({**VALUES, "MICE_OCR_PARSER_CONCURRENCY": str(value)})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["MICE_OCR_PARSER_CONCURRENCY"], value)
        for value in (0, 33):
            self.assertFalse(PerformanceForm({**VALUES, "MICE_OCR_PARSER_CONCURRENCY": str(value)}).is_valid())
        self.assertFalse(PerformanceForm({**VALUES, "MICE_SURYA_CONCURRENCY": "5"}).is_valid())

    def test_service_groups_contain_each_field_once(self):
        form = PerformanceForm(VALUES)
        groups = form.service_groups({"neural": {"cpus": 4, "memory_mib": 8192}})
        names = [field.name for group in groups for field in group["fields"]]
        self.assertCountEqual(names, list(form.fields))
        neural = next(group for group in groups if group["id"] == "neural")
        self.assertEqual(neural["actual"], [("neural", {"cpus": 4, "memory_mib": 8192})])
        self.assertIn("MICE_NEURAL_INTEROP_THREADS", [field.name for field in neural["fields"]])
        sections = form.service_sections()
        self.assertEqual(
            [(section["id"], [group["id"] for group in section["groups"]]) for section in sections],
            [("mail", ["analysis", "parser"]), ("learning", ["neural", "ml", "semantic"]),
             ("ocr", ["ocr-parser", "ocr-surya", "ocr-gateway", "ocr-queue"])],
        )
        self.assertCountEqual(
            [field.name for section in sections for group in section["groups"] for field in group["fields"]],
            list(form.fields),
        )

    def test_old_saved_settings_receive_resource_defaults(self):
        from records.performance import declared, env_text
        old = {key: declared()[key] for key in tuple(VALUES)[:4]}
        self.assertIn("MICE_PARSER_MEMORY=", env_text({**declared(), **old}))


class PerformancePageTests(TestCase):
    def setUp(self):
        from records import performance_files
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "exchange"
        patcher = patch.object(performance_files, "DIRECTORY", self.directory)
        patcher.start()
        self.addCleanup(patcher.stop)
        user = User.objects.create_superuser("performance-admin", "test-password-long")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()

    @override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=False)
    def test_save_file_and_export_without_queue(self):
        from records import performance_files
        self.assertContains(self.client.get("/settings/performance/"), "Производительность")
        self.assertEqual(self.client.post("/settings/performance/", VALUES).status_code, 302)
        saved = performance_files.read("performance.json")
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["values"]["MICE_PARSER_MEMORY"], 3072)
        self.assertTrue(saved["values"]["MICE_UNIFIED_ANALYSIS_ENABLED"])
        self.assertEqual(set(saved["values"]), set(VALUES))
        self.assertFalse(Setting.objects.filter(pk="performance_apply").exists())
        self.assertEqual((self.directory / "performance.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue(Setting.objects.get(pk="performance_deployment").value["MICE_UNIFIED_ANALYSIS_ENABLED"])
        response = self.client.get("/settings/performance/?download=env")
        self.assertContains(response, "MICE_ANALYSIS_CONCURRENCY=2")
        self.assertContains(self.client.get("/settings/performance/"), "./apply-performance.sh")
        self.assertContains(self.client.get("/settings/performance/"), "Требуется применение администратором")

    def test_grouped_page_renders_each_control_and_preserves_invalid_input(self):
        from records.performance import KEYS, PERFORMANCE_GROUPS
        response = self.client.get("/settings/performance/")
        for key in KEYS:
            self.assertContains(response, f'name="{key}"', count=1)
        for group_id, *_ in PERFORMANCE_GROUPS:
            self.assertContains(response, f'id="performance-{group_id}"')
        self.assertContains(response, "Показать технические параметры .env")
        response = self.client.post("/settings/performance/",
            {**VALUES, "MICE_OCR_PARSER_CONCURRENCY": "33"})
        self.assertContains(response, 'value="33"', status_code=400)
        self.assertContains(response, 'id="performance-ocr-parser"', status_code=400)
        self.assertFalse(Setting.objects.filter(pk="performance_deployment").exists())

    def test_invalid_and_legacy_actions_do_not_publish(self):
        for action in ("stage", "apply"):
            self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "action": action}).status_code, 400)
        self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "MICE_PARSER_CONCURRENCY": "5"}).status_code, 400)
        self.assertFalse(self.directory.exists())

    def test_saved_legacy_settings_are_prefill_only_and_old_queue_does_not_block(self):
        from records import performance_files
        Setting.objects.create(pk="performance_deployment", value={"MICE_ANALYSIS_CONCURRENCY": 1})
        Setting.objects.create(pk="performance_apply", value={"state": "queued"})
        self.assertEqual(self.client.get("/settings/performance/").status_code, 200)
        self.assertIsNone(performance_files.read("performance.json"))
        self.assertEqual(self.client.post("/settings/performance/", VALUES).status_code, 302)
        self.assertEqual(performance_files.read("performance.json")["values"]["MICE_ANALYSIS_CONCURRENCY"], 2)

    def test_failed_file_write_does_not_save_database(self):
        with patch("records.performance_files.write", side_effect=OSError("read-only")):
            response = self.client.post("/settings/performance/", VALUES)
        self.assertContains(response, "Не удалось записать файл настроек", status_code=400)
        self.assertFalse(Setting.objects.filter(pk="performance_deployment").exists())

    def test_status_snapshot_is_separate_from_request(self):
        from records import performance_files
        self.assertEqual(self.client.post("/settings/performance/", VALUES).status_code, 302)
        values = performance_files.read("performance.json")["values"]
        performance_files.write("status.json", {"values": values, "state": "failed",
            "host": {"memory_mib": 30720, "cpus": 16}})
        self.assertContains(self.client.get("/settings/performance/"), "Применение не завершено")
        self.assertEqual(performance_files.read("performance.json")["values"], values)
