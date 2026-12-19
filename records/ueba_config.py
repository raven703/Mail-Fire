"""Scoped, opt-in UEBA configuration. No access to mail contents on settings GET."""
from ipaddress import ip_address
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import forms
from django.db import transaction
from django.utils import timezone

from pipeline.smtp_config import internal_domains
from pipeline.models import PeriodicSchedule
from records.models import Audit, Setting
from records.ueba_engine import FEATURES, default_detectors

KEY = "ueba_configuration"
SCHEDULE = "9f644100-0000-4000-8000-000000000008"


def defaults():
    return {"enabled": False, "generation": 1, "domains": [], "trusted_peers": [],
            "include_unlinked": True, "include_employees": True, "include_service": True,
            "exclude_spam": True, "history_days": 90, "retention_days": 180, "timezone": "UTC",
            "work_start": 9, "work_end": 18, "forest_enabled": True, "forest_sensitivity": "medium",
            "detectors": default_detectors()}


def with_registry(config):
    # Reuse the already configured corporate domain registry shared by SMTP
    # and DLP direction classification. UEBA narrows it explicitly; changes
    # to the registry cannot silently expand or invalidate the perimeter.
    try:
        available = sorted({item.strip() for item in internal_domains().split(",") if item.strip()})
    except ValueError:
        available = []
    return {**config, "available_domains": available,
            "scope_valid": set(config.get("domains", [])).issubset(available)}


def configuration():
    data = Setting.objects.filter(pk=KEY).values_list("value", flat=True).first()
    return with_registry({**defaults(), **data} if isinstance(data, dict) else defaults())


def active(config):
    return bool(config.get("enabled") and config.get("domains") and config.get("scope_valid", True))


class UebaSettingsForm(forms.Form):
    enabled = forms.BooleanField(required=False, label="Включить UEBA")
    domains = forms.MultipleChoiceField(required=False, label="Контролируемые корпоративные домены",
        widget=forms.CheckboxSelectMultiple,
        help_text="Выберите из внутренних доменов MICE. Поддомены выбираются отдельно.")
    trusted_peers = forms.CharField(required=False, label="IP доверенных SMTP-шлюзов", max_length=8192,
        widget=forms.Textarea(attrs={"rows": 2}), help_text="Один точный IP на строку. Шлюз должен удалять поддельные антиспам-заголовки.")
    include_employees = forms.BooleanField(required=False, label="Сотрудники из справочника в заданных доменах")
    include_unlinked = forms.BooleanField(required=False, label="Внутренние адреса без владельца")
    include_service = forms.BooleanField(required=False, label="Отдельные профили служебных и общих ящиков, рассылок")
    exclude_spam = forms.BooleanField(required=False, label="Исключать подтверждённый входящий спам из обычной статистики")
    history_days = forms.TypedChoiceField(coerce=int, choices=[(30, "30 дней"), (60, "60 дней"), (90, "90 дней")], label="Окно истории")
    retention_days = forms.IntegerField(min_value=90, max_value=3650, label="Хранение агрегатов и сигналов, дней")
    timezone = forms.CharField(max_length=100, label="Часовой пояс анализа (IANA)")
    work_start = forms.IntegerField(min_value=0, max_value=23, label="Начало рабочего времени (час)")
    work_end = forms.IntegerField(min_value=1, max_value=24, label="Конец рабочего времени (час)")
    forest_enabled = forms.BooleanField(required=False, label="Isolation Forest")
    forest_sensitivity = forms.ChoiceField(choices=[("low", "Низкая"), ("medium", "Средняя"), ("high", "Высокая")], label="Чувствительность Isolation Forest")

    def __init__(self, *args, config=None, **kwargs):
        config = config or with_registry(defaults())
        initial = {**config, "trusted_peers": "\n".join(config["trusted_peers"])}
        for key, options in config["detectors"].items():
            for field, value in options.items():
                initial[key + "_" + field] = value
        kwargs.setdefault("initial", initial)
        super().__init__(*args, **kwargs)
        self.fields["domains"].choices = [(name, name) for name in config.get("available_domains", [])]
        for key, (_, unit, _, threshold) in FEATURES.items():
            self.fields[key + "_enabled"] = forms.BooleanField(required=False, label="Включён")
            self.fields[key + "_mode"] = forms.ChoiceField(label="Режим", choices=[
                ("auto", "Автоматический"), ("manual", "Ручной"), ("combined", "Комбинированный")])
            self.fields[key + "_sensitivity"] = forms.ChoiceField(label="Чувствительность",
                choices=[("low", "Низкая"), ("medium", "Средняя"), ("high", "Высокая")])
            self.fields[key + "_threshold"] = forms.IntegerField(label="Ручной порог (" + unit + ")",
                min_value=1, max_value=10**14, initial=threshold)

    def clean_domains(self):
        return sorted(set(self.cleaned_data["domains"]))

    def clean_trusted_peers(self):
        try:
            return sorted({str(ip_address(value.strip())) for value in self.cleaned_data["trusted_peers"].replace(",", "\n").splitlines() if value.strip()})
        except ValueError:
            raise forms.ValidationError("Укажите точные IP-адреса шлюзов, без масок и DNS.") from None

    def clean_timezone(self):
        try:
            ZoneInfo(self.cleaned_data["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError("Укажите существующий часовой пояс, например Europe/Moscow.") from None
        return self.cleaned_data["timezone"]

    def clean(self):
        data = super().clean()
        if data.get("enabled") and not data.get("domains"):
            self.add_error("domains", "Для включения UEBA задайте корпоративные домены.")
        if data.get("work_start", 0) >= data.get("work_end", 24):
            self.add_error("work_end", "Конец рабочего времени должен быть позже начала.")
        if data.get("retention_days", 90) < data.get("history_days", 90):
            self.add_error("retention_days", "Срок хранения не может быть меньше окна профиля.")
        return data

    def values(self):
        values = {key: self.cleaned_data[key] for key in defaults() if key not in {"generation", "detectors"}}
        values["detectors"] = {key: {field: self.cleaned_data[key + "_" + field]
                                   for field in ("enabled", "mode", "sensitivity", "threshold")} for key in FEATURES}
        return values


@transaction.atomic
def save(form, actor):
    row, _ = Setting.objects.get_or_create(pk=KEY, defaults={"value": defaults()})
    row = Setting.objects.select_for_update().get(pk=KEY)
    old = {**defaults(), **row.value}
    values = form.values()
    # A changed perimeter/time basis has a distinct generation; previous
    # historical findings are preserved and do not contaminate the new scope.
    scope_fields = {"domains", "trusted_peers", "include_unlinked", "include_employees", "include_service",
                    "exclude_spam", "history_days", "timezone", "work_start", "work_end"}
    values["generation"] = old["generation"] + int(any(old[key] != values[key] for key in scope_fields))
    if old.get("peer_key"):
        values["peer_key"] = old["peer_key"]
    row.value = values
    row.save(update_fields=["value"])
    PeriodicSchedule.objects.filter(pk=SCHEDULE).update(enabled=active(with_registry(values)), next_due=timezone.now())
    Audit.objects.create(actor=actor, action="ueba_settings", target=KEY,
                         details={"enabled": values["enabled"], "generation": values["generation"],
                                  "domains": values["domains"]})
    return values
