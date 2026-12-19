from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("records", "0030_directory_sources")]
    operations = [
        migrations.CreateModel(name="UebaDay", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("generation", models.PositiveIntegerField()),
            ("date", models.DateField()),
            ("stage", models.CharField(default="collecting", max_length=16)),
            ("closed", models.BooleanField(default=False)),
            ("cursor_at", models.DateTimeField(blank=True, null=True)),
            ("cursor_pk", models.CharField(blank=True, default="", max_length=36)),
            ("score_after", models.BigIntegerField(default=0)),
            ("processed", models.PositiveBigIntegerField(default=0)),
            ("unparsed", models.PositiveBigIntegerField(default=0)),
            ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
        ], options={"constraints": [models.UniqueConstraint(fields=["generation", "date"], name="ueba_day_generation_date")]}),
        migrations.CreateModel(name="UebaProfile", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("generation", models.PositiveIntegerField()),
            ("key", models.CharField(max_length=350)),
            ("identity", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                           related_name="+", to="records.identity")),
            ("label", models.CharField(max_length=320)),
            ("department", models.CharField(blank=True, default="", max_length=200)),
            ("kind", models.CharField(default="employee", max_length=16)),
            ("status", models.CharField(default="collecting", max_length=20)),
            ("observed_days", models.PositiveIntegerField(default=0)),
            ("observed_messages", models.PositiveBigIntegerField(default=0)),
            ("last_activity", models.DateTimeField(blank=True, null=True)),
            ("evaluated_day", models.DateField(blank=True, null=True)),
            ("score", models.PositiveSmallIntegerField(blank=True, null=True)),
            ("baseline", models.JSONField(blank=True, default=dict)),
        ], options={"constraints": [models.UniqueConstraint(fields=["generation", "key"], name="ueba_profile_generation_key")],
                    "indexes": [models.Index(fields=["generation", "status"], name="ueba_profile_status_idx")]}),
        migrations.CreateModel(name="UebaDaily", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("day", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="features", to="records.uebaday")),
            ("profile", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="days", to="records.uebaprofile")),
            ("department", models.CharField(blank=True, default="", max_length=200)),
            ("values", models.JSONField(default=dict)),
            ("peer_hashes", models.JSONField(default=list)),
            ("training_allowed", models.BooleanField(default=False)),
        ], options={"constraints": [models.UniqueConstraint(fields=["day", "profile"], name="ueba_daily_profile_day")]}),
        migrations.CreateModel(name="UebaSignal", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("daily", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="signals", to="records.uebadaily")),
            ("detector", models.CharField(max_length=48)),
            ("engine", models.CharField(max_length=16)),
            ("score", models.PositiveSmallIntegerField()),
            ("details", models.JSONField(default=dict)),
            ("status", models.CharField(default="new", max_length=16)),
            ("current", models.BooleanField(default=True)),
            ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ("reviewed_by", models.CharField(blank=True, default="", max_length=36)),
            ("reviewed_at", models.DateTimeField(blank=True, null=True)),
        ], options={"constraints": [models.UniqueConstraint(fields=["daily", "detector"], name="ueba_signal_daily_detector")],
                    "indexes": [models.Index(fields=["status", "-updated_at"], name="ueba_signal_status_idx")]}),
    ]
