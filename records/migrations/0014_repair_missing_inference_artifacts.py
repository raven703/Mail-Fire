from django.db import migrations


def repair(apps, schema_editor):
    from records.model_artifacts import repair_missing_artifacts

    repair_missing_artifacts(
        using=schema_editor.connection.alias,
        model_class=apps.get_model('records', 'MLModel'),
        artifact_class=apps.get_model('records', 'InferenceArtifact'),
    )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('records', '0013_merge_deployed_category_risk')]
    operations = [migrations.RunPython(repair, migrations.RunPython.noop)]
