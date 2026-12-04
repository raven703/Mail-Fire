from django.apps import AppConfig


class RecordsConfig(AppConfig):
    name = 'records'

    def ready(self):
        from records import search  # noqa: F401