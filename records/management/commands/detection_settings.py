import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from records.detection_settings import apply_settings, export_settings, inspect, parse


class Command(BaseCommand):
    help = 'Export or validate/import native detection settings; no weights or deployment gates'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['export', 'import'])
        parser.add_argument('path', type=Path)
        parser.add_argument('--commit', action='store_true')
        parser.add_argument('--stage-categories', action='store_true')
        parser.add_argument('--overwrite', action='store_true')

    def handle(self, *args, **options):
        try:
            if options['action'] == 'export':
                with options['path'].open('x') as stream:
                    json.dump(export_settings(), stream, ensure_ascii=False, indent=2)
            else:
                pack = parse(options['path'].read_bytes())
                inspect(pack, require_models=not options['stage_categories'])
                if options['commit']:
                    report = apply_settings(pack, 'management-command', stage_categories=options['stage_categories'], overwrite=options['overwrite'])
                    if report:
                        self.stdout.write(json.dumps(report, ensure_ascii=False))
                self.stdout.write('Committed' if options['commit'] else 'Validated; no changes (--commit to apply)')
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise CommandError(str(exc)) from exc