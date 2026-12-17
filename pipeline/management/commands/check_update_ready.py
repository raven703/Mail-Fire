"""Read-only migration preflight; safe to run before stopping the application."""
from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


class Command(BaseCommand):
    help = 'Reject schema downgrades and unfinished analysis before data migrations.'

    def handle(self, *args, **options):
        executor = MigrationExecutor(connection)
        known = set(executor.loader.disk_migrations)
        known.update(x for migration in executor.loader.disk_migrations.values() for x in migration.replaces)
        unknown = set(executor.loader.applied_migrations) - known
        if unknown:
            raise CommandError('Unknown applied migrations: ' + repr(sorted(unknown)))
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        if any(backwards for _, backwards in plan):
            raise CommandError('Backward migrations are not supported')
        editor = type('Preflight', (), {'connection': connection})()
        for migration, _ in plan:
            # Hooks must remain read-only and use models available before DDL.
            from importlib import import_module
            hook = getattr(import_module(migration.__module__), 'preflight', None)
            if hook:
                try:
                    hook(apps, editor)
                except ValueError as exc:
                    raise CommandError(str(exc)) from exc
        self.stdout.write('Update preflight: OK')