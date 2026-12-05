"""Commit schema separately so an interrupted backfill can be restarted."""
from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('records', '0011_model_artifact_identity')]
    operations = [migrations.RunPython(
        import_module('records.migrations.0011_model_artifact_identity').backfill,
        migrations.RunPython.noop,
    )]