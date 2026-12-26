from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0037_image_fingerprints")]
    operations = [
        migrations.AddField(
            model_name="category", name="mail_directions",
            field=models.JSONField(default=list, blank=True),
        ),
    ]
