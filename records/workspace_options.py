"""Small, bounded settings for interactive workspace performance."""
from django.conf import settings
from django import forms
from records.models import Setting

KEY = "workspace_performance"
DEFAULTS = {"prefetch": True, "previous": 2, "next": 4,
            "projection": True, "hot_hours": 48, "warm_batch": 50, "sql_timing": False,
            "redis_enabled": True, "cache_ttl": 15, "redis_memory": 256}


def options():
    raw = Setting.objects.filter(pk=KEY).values_list("value", flat=True).first()
    values = DEFAULTS.copy()
    if isinstance(raw, dict):
        for name in ("prefetch", "projection", "sql_timing", "redis_enabled"):
            if type(raw.get(name)) is bool:
                values[name] = raw[name]
        for name, lo, hi in (("previous", 0, 4), ("next", 0, 6),
                             ("hot_hours", 1, 168), ("warm_batch", 10, 100),
                             ("cache_ttl", 1, 15), ("redis_memory", 32, 256)):
            if type(raw.get(name)) is int and lo <= raw[name] <= hi:
                values[name] = raw[name]
    values["prefetch"] &= getattr(settings, "MICE_WORKSPACE_PREFETCH_ENABLED", True)
    values["sql_timing"] |= getattr(settings, "MICE_WORKSPACE_SQL_TIMING", False)
    return values


class WorkspaceOptionsForm(forms.Form):
    redis_enabled = forms.BooleanField(required=False, label="Использовать настроенный Redis-кеш")
    redis_memory = forms.IntegerField(min_value=32, max_value=256, label="Лимит данных Redis, МиБ")
    cache_ttl = forms.IntegerField(min_value=1, max_value=15, label="Срок хранения точных счётчиков, секунд")
    prefetch = forms.BooleanField(required=False, label="Предварительная загрузка страниц")
    previous = forms.IntegerField(min_value=0, max_value=4, label="Предыдущих страниц")
    next = forms.IntegerField(min_value=0, max_value=6, label="Следующих страниц")
    projection = forms.BooleanField(required=False, label="Использовать сводные статусы и прогрев")
    hot_hours = forms.IntegerField(min_value=1, max_value=168, label="Горячие данные, часов")
    warm_batch = forms.IntegerField(min_value=10, max_value=100, label="Записей за один цикл прогрева")
    sql_timing = forms.BooleanField(required=False, label="Диагностика времени SQL и Web")
