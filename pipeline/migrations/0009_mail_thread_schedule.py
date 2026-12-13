from django.db import migrations

SCHEDULE = "9f644100-0000-4000-8000-000000000005"


def seed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).get_or_create(
        pk=SCHEDULE, defaults={"kind": "maintenance.mail_threads", "interval_seconds": 30},
    )


def unseed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).filter(pk=SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [("pipeline", "0008_technical_retention"),
                    ("records", "0016_mailthread_mailthreadentry_mailthreadtoken")]
    operations = [migrations.RunPython(seed, unseed)]