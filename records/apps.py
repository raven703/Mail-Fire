from django.apps import AppConfig


class RecordsConfig(AppConfig):
    name = 'records'

    def ready(self):
        from records import search, span_review  # noqa: F401
