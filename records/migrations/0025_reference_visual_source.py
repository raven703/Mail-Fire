from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("records", "0024_workspace_cache_revisions")]
    operations = [
        migrations.AddField(
            model_name="reference",
            name="visual_source",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name="+", to="records.blob",
            ),
        ),
    ]
