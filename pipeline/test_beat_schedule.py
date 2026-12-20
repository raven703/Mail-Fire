from django.test import SimpleTestCase

from mice.celery import app


class BeatScheduleTests(SimpleTestCase):
    def test_all_seeded_schedules_have_one_maintenance_trigger(self):
        periodic = [entry for entry in app.conf.beat_schedule.values()
                    if entry["task"] == "pipeline.periodic"]
        self.assertCountEqual(
            [entry["args"][0] for entry in periodic],
            [f"9f644100-0000-4000-8000-{number:012d}" for number in range(1, 9)],
        )
        for entry in periodic:
            self.assertEqual(entry["options"]["queue"], "maintenance")
            self.assertEqual(entry["options"]["routing_key"], "maintenance")
