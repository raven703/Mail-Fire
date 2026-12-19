import uuid

from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("records", "0029_communication_catalog")]
    operations = [
        migrations.CreateModel(
            name="DirectorySource",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=120, unique=True)),
                ("provider", models.CharField(max_length=16, default="ad")),
                ("host", models.CharField(max_length=253)),
                ("port", models.PositiveIntegerField(default=636)),
                ("protocol", models.CharField(max_length=16, default="ldaps")),
                ("bind_dn", models.CharField(max_length=512)),
                ("encrypted_password", models.TextField()),
                ("ca_pem", models.TextField(blank=True, default="")),
                ("base_dn", models.CharField(max_length=1024)),
                ("search_filter", models.CharField(max_length=2048, blank=True, default="")),
                ("attribute_map", models.JSONField(blank=True, default=dict)),
                ("enabled", models.BooleanField(default=True)),
                ("auto_sync", models.BooleanField(default=False)),
                ("interval_minutes", models.PositiveIntegerField(default=60)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("last_attempt", models.DateTimeField(blank=True, null=True)),
                ("last_success", models.DateTimeField(blank=True, null=True)),
                ("last_result", models.JSONField(blank=True, default=dict)),
            ],
        ),
        migrations.AddField("directoryemployee", "source", models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
            related_name="employees", to="records.directorysource")),
        migrations.AddField("directoryemployee", "last_seen", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("directoryemployee", "active", models.BooleanField(default=True)),
        migrations.CreateModel(
            name="DirectorySyncRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("status", models.CharField(max_length=16)),
                ("summary", models.JSONField(default=dict)),
                ("source", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                    related_name="runs", to="records.directorysource")),
            ],
            options={"indexes": [models.Index(fields=["source", "-created_at"], name="directory_run_date_idx")]},
        ),
    ]
