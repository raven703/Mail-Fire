from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0025_reference_visual_source")]
    operations = [
        migrations.AddField(model_name="message", name="mail_exclusion", field=models.JSONField(default=dict)),
    ]
