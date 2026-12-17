"""Repair installations that already applied the draft performance migration."""
from importlib import import_module

from django.db import migrations


def repair_indexes(apps, schema_editor):
    original = import_module('records.migrations.0021_workspace_search_indexes')
    with schema_editor.connection.cursor() as cursor:
        for name, table, definition in original.INDEXES:
            if 'gin_trgm_ops' not in definition:
                continue
            cursor.execute('SELECT pg_get_indexdef(i.indexrelid), i.indisvalid FROM pg_index i '
                           'JOIN pg_class c ON c.oid = i.indexrelid '
                           'JOIN pg_namespace n ON n.oid = c.relnamespace '
                           'WHERE n.nspname = current_schema() AND c.relname = %s', [name])
            row = cursor.fetchone()
            if row and row[1] and 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456' in row[0]:
                continue
            # No source table rewrite or long exclusive table lock. Concurrent
            # DML remains available on hosts that installed the draft indexes.
            cursor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
            cursor.execute(f'CREATE INDEX CONCURRENTLY {name} ON {table} {original.index_definition(definition)}')


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('records', '0022_message_summary')]
    operations = [migrations.RunPython(repair_indexes, migrations.RunPython.noop)]