from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0026_mail_exclusion")]
    operations = [migrations.AddConstraint(
        model_name="outbox",
        constraint=models.UniqueConstraint(
            fields=("incident", "destination"), name="outbox_incident_destination_unique"),
    )]