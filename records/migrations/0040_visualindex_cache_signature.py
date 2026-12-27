from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0039_explicit_ml_bindings")]

    operations = [
        migrations.AddField(
            model_name="visualindex",
            name="cache_signature",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
