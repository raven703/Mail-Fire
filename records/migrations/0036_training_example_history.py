import uuid

from django.contrib.postgres.functions import RandomUUID
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("records", "0035_analytics_removals")]
    operations = [
        migrations.AddField(
            model_name="trainingexample", name="training_revision",
            # PostgreSQL evaluates the volatile default separately for each legacy row.
            field=models.UUIDField(db_default=RandomUUID(), editable=False),
        ),
        migrations.AlterField(
            model_name="trainingexample", name="training_revision",
            field=models.UUIDField(default=uuid.uuid4, editable=False),
        ),
        migrations.AddField(
            model_name="trainingexample", name="source_message",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name="+", to="records.message"),
        ),
        migrations.CreateModel(
            name="TrainingExampleUse",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("revision", models.UUIDField()),
                ("role", models.CharField(choices=[("train", "Train"), ("validation", "Validation"), ("test", "Test"), ("duplicate", "Duplicate")], max_length=16)),
                ("example", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="training_uses", to="records.trainingexample")),
                ("model", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="example_uses", to="records.mlmodel")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("example", "model"), name="training_example_model_unique")]},
        ),
        migrations.RunSQL("""
            CREATE FUNCTION mice_training_example_revision() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.text IS DISTINCT FROM OLD.text OR NEW.labels IS DISTINCT FROM OLD.labels THEN
                    NEW.training_revision := gen_random_uuid();
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER training_example_revision BEFORE UPDATE OF text, labels ON training_examples
            FOR EACH ROW EXECUTE FUNCTION mice_training_example_revision();
        """, """
            DROP TRIGGER training_example_revision ON training_examples;
            DROP FUNCTION mice_training_example_revision();
        """),
        # Only recover original messages when an explicit, unambiguous creation audit exists.
        migrations.RunSQL("""
            WITH sources AS (
                SELECT details->>'example_id' AS example_id, min(target) AS message_id
                FROM audit
                WHERE action = 'ml_label_from_message' AND details ? 'example_id'
                GROUP BY details->>'example_id'
                HAVING count(DISTINCT target) = 1
            )
            UPDATE training_examples e SET source_message_id = s.message_id
            FROM sources s JOIN messages m ON m.id = s.message_id
            WHERE e.id = s.example_id AND e.source = 'message' AND e.source_message_id IS NULL;
            UPDATE training_examples e SET source_message_id = i.message_id
            FROM incidents i JOIN messages m ON m.id = i.message_id
            WHERE e.source_incident_id = i.id AND e.source_message_id IS NULL;
        """, migrations.RunSQL.noop),
    ]
