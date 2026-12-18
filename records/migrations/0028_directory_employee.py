from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("records", "0027_outbox_unique_destination")]
    operations = [
        migrations.CreateModel(
            name="DirectoryEmployee",
            fields=[
                ("source_key", models.CharField(max_length=73, primary_key=True, serialize=False)),
                ("identity", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                  related_name="directory_employee", to="records.identity")),
            ],
        ),
    ]
