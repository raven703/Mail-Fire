from django.db import migrations, models

GROUPS = ("neural", "neural_training", "semantic", "ingestion", "analysis",
          "extraction", "ocr", "ocr_deep", "detection", "ml", "llm", "policy",
          "notifications", "training", "maintenance")


class Migration(migrations.Migration):
    dependencies = [("pipeline", "0012_ueba_schedule")]
    operations = [
        migrations.AlterField(model_name="workitem", name="queue",
                              field=models.CharField(choices=[(group, group) for group in GROUPS], max_length=24)),
    ]
