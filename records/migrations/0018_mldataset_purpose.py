from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("records", "0017_mlmodel_inference_config")]
    operations = [
        migrations.AddField(
            model_name="mldataset", name="purpose",
            field=models.CharField(max_length=16, default="training", choices=[
                ("training", "Обучение"), ("quality", "Контроль качества"),
                ("technical", "Техническая проверка"),
            ]),
        ),
    ]
