from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("records", "0028_directory_employee")]
    operations = [
        migrations.AddField("identity", "position", models.CharField(max_length=200, blank=True, default="")),
        migrations.AddField("identity", "login", models.CharField(max_length=200, blank=True, default="")),
        migrations.AddField("identity", "phone", models.CharField(max_length=100, blank=True, default="")),
        migrations.AddField("identity", "organization", models.CharField(max_length=200, blank=True, default="")),
        migrations.AddField("identity", "manager", models.CharField(max_length=300, blank=True, default="")),
        migrations.AddField("identity", "active", models.BooleanField(default=True)),
        migrations.AddField("address", "is_primary", models.BooleanField(default=False)),
        migrations.AddConstraint("address", models.UniqueConstraint(
            fields=["identity"], condition=models.Q(is_primary=True, identity__isnull=False),
            name="address_one_primary_per_identity")),
        migrations.CreateModel(
            name="CommunicationProjection",
            fields=[
                ("message", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                    primary_key=True, related_name="communication_projection", serialize=False, to="records.message")),
                ("fingerprint", models.CharField(max_length=64)),
            ],
        ),
        migrations.CreateModel(
            name="CommunicationEdge",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("sender", models.CharField(max_length=320, blank=True, default="")),
                ("recipient", models.CharField(max_length=320, blank=True, default="")),
                ("observed_at", models.DateTimeField()),
                ("projection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                    related_name="edges", to="records.communicationprojection")),
            ],
            options={"indexes": [
                models.Index(fields=["sender", "-observed_at"], name="comm_sender_date_idx"),
                models.Index(fields=["recipient", "-observed_at"], name="comm_recipient_date_idx"),
            ], "constraints": [models.UniqueConstraint(fields=["projection", "sender", "recipient"],
                name="comm_edge_message_pair")]},
        ),
    ]
