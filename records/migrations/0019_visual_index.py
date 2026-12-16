from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone
import pgvector.django


class Migration(migrations.Migration):
    dependencies = [("records", "0018_mldataset_purpose")]
    operations = [
        migrations.CreateModel(name="VisualIndex", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("source_sha", models.CharField(max_length=64, db_index=True)),
            ("model", models.CharField(max_length=160)),
            ("complete", models.BooleanField(default=False)),
            ("errors", models.JSONField(default=list)),
            ("pages", models.PositiveIntegerField(default=0)),
            ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ("attachment", models.OneToOneField(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="visual_index", to="records.attachment")),
            ("reference", models.OneToOneField(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="visual_index", to="records.reference")),
        ], options={"constraints": [models.CheckConstraint(
            condition=(models.Q(attachment__isnull=False, reference__isnull=True) |
                       models.Q(attachment__isnull=True, reference__isnull=False)),
            name="visual_index_one_source")]}),
        migrations.CreateModel(name="VisualRegion", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("page", models.PositiveIntegerField()),
            ("page_index", models.PositiveIntegerField()),
            ("part", models.CharField(max_length=512, default="")),
            ("box", models.JSONField()),
            ("rotation", models.PositiveSmallIntegerField(default=0)),
            ("embedding", pgvector.django.VectorField(dimensions=384)),
            ("index", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="regions", to="records.visualindex")),
        ], options={"indexes": [models.Index(fields=["index", "page_index"], name="records_vis_index_i_4ac752_idx")]}),
    ]
