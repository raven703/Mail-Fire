from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('policy_engine', '0001_initial')]
    operations = [
        migrations.AddField('evaluation', 'decisions', models.JSONField(default=list)),
        migrations.AddField('evaluation', 'risk_findings', models.JSONField(default=list)),
    ]