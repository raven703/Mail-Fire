from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('records', '0008_rename_confidential_category')]
    operations = [migrations.AddField(model_name='category', name='combination', field=models.JSONField(default=dict))]