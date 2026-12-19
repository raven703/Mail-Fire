from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("records", "0031_ueba")]
    operations = [
        migrations.AddField("uebaday", "sweep", models.PositiveIntegerField(default=1)),
        migrations.AddField("uebadaily", "sweep", models.PositiveIntegerField(default=0)),
        migrations.AddField("uebadaily", "pending_values", models.JSONField(default=dict)),
        migrations.AddField("uebadaily", "pending_peers", models.JSONField(default=list)),
        migrations.CreateModel(name="UebaObservation", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("day", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                      related_name="observations", to="records.uebaday")),
            ("message_id", models.CharField(max_length=36)),
            ("entities", models.JSONField(default=dict)),
            ("profile_keys", models.JSONField(default=list)),
        ], options={"constraints": [models.UniqueConstraint(fields=["day", "message_id"],
                                                           name="ueba_observation_day_message")]}),
    ]