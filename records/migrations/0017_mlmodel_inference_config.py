from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0016_mailthread_mailthreadentry_mailthreadtoken")]

    operations = [
        migrations.AddField(
            model_name="mlmodel",
            name="inference_config",
            field=models.JSONField(default=dict, blank=True),
        ),
    ]
