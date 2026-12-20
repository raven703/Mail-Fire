from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("records", "0033_analytics_dependencies")]
    operations = [
        migrations.RunSQL(
            "CREATE INDEX mice_ueba_job_progress ON mice_work_items (created_at DESC) "
            "WHERE kind = 'maintenance.ueba'",
            "DROP INDEX mice_ueba_job_progress",
        ),
    ]
