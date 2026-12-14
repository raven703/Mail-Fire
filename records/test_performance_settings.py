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

    def test_old_saved_settings_receive_resource_defaults(self):
        from records.performance import declared, env_text
        old = {key: declared()[key] for key in tuple(VALUES)[:4]}
        self.assertIn("MICE_PARSER_MEMORY=", env_text({**declared(), **old}))


class PerformancePageTests(TestCase):
    def test_stage_without_host_timer_queues_write_only(self):
        user = User.objects.create_superuser("performance-stage", "test-password-long")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()
        self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "action": "stage"}).status_code, 302)
        task = Setting.objects.get(pk="performance_apply").value
        self.assertEqual(task["mode"], "stage")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["values"]["MICE_PARSER_MEMORY"], 3072)
        self.assertContains(self.client.get("/settings/performance/"), "Контейнеры не будут перезапущены")

    def test_apply_requires_host_and_queues_validated_values(self):
        import time
        user = User.objects.create_superuser("performance-applier", "test-password-long")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()
        self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "action": "apply"}).status_code, 400)
        Setting.objects.create(pk="performance_host", value={"at": time.time()})
        self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "action": "apply"}).status_code, 302)
        task = Setting.objects.get(pk="performance_apply").value
        self.assertEqual(task["state"], "queued")
        self.assertTrue(task["values"]["MICE_UNIFIED_ANALYSIS_ENABLED"])
        self.assertEqual(self.client.post("/settings/performance/", {**VALUES, "action": "save"}).status_code, 400)

    @override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=False)
    def test_save_and_export_are_not_hot_application(self):
        user = User.objects.create_superuser("performance-admin", "test-password-long")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()
        self.assertContains(self.client.get("/settings/performance/"), "Производительность")
        self.assertEqual(self.client.post("/settings/performance/", VALUES).status_code, 302)
        self.assertTrue(Setting.objects.get(pk="performance_deployment").value["MICE_UNIFIED_ANALYSIS_ENABLED"])
        response = self.client.get("/settings/performance/?download=env")
        self.assertContains(response, "MICE_UNIFIED_ANALYSIS_ENABLED=true")
        self.assertContains(response, "MICE_ANALYSIS_CONCURRENCY=2")
        self.assertContains(self.client.get("/settings/performance/"), "Требуется применение администратором")
