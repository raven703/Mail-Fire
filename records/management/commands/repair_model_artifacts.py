from django.core.management.base import BaseCommand, CommandError

from records.model_artifacts import repair_missing_artifacts


class Command(BaseCommand):
    help = 'Восстановить отсутствующие артефакты из сохранённых ML-моделей.'

    def handle(self, *args, **options):
        try:
            count = repair_missing_artifacts()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f'Восстановлено записей моделей: {count}'))
