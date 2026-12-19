"""Forms and persistence for administrator-owned directory connection profiles."""
import ipaddress
import json
import re
import ssl
from datetime import timedelta

from django import forms
from django.db import transaction
from django.utils import timezone

from records.ad_client import (ATTRIBUTE_KEYS, PROVIDERS, DirectoryConfig, DirectoryError, default_mapping)
from records.directory_credentials import decrypt_password, encrypt_password
from records.models import Audit, DirectorySource, DirectorySyncRun

PROTOCOLS = (("ldaps", "LDAPS (TLS)"), ("starttls", "LDAP + StartTLS"), ("ldap", "LDAP без шифрования"))
ATTR_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,80}$")
HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class SourceForm(forms.ModelForm):
    provider = forms.ChoiceField(choices=PROVIDERS, label="Тип каталога")
    protocol = forms.ChoiceField(choices=PROTOCOLS, label="Протокол")
    password = forms.CharField(label="Пароль", required=False, strip=False, max_length=4096,
                               widget=forms.PasswordInput(render_value=False),
                               help_text="При редактировании пустое поле сохраняет текущий пароль.")
    allow_plain = forms.BooleanField(label="Разрешить открытый LDAP для изолированной сети", required=False)
    port = forms.IntegerField(label="Порт", min_value=1, max_value=65535)
    interval_minutes = forms.IntegerField(label="Интервал синхронизации, мин", min_value=15, max_value=10080)
    ca_pem = forms.CharField(label="Доверенный CA (PEM)", required=False, max_length=65536,
                             widget=forms.Textarea(attrs={"rows": 3}),
                             help_text="Необязательно, если сертификат сервера доверен системному хранилищу.")
    attribute_map = forms.JSONField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = DirectorySource
        fields = ["name", "provider", "host", "protocol", "port", "bind_dn", "password", "base_dn",
                  "search_filter", "ca_pem", "attribute_map", "enabled", "auto_sync", "interval_minutes", "allow_plain"]
        labels = {"name": "Название", "host": "Сервер (DNS или IP)", "bind_dn": "Служебная учётная запись (DN/UPN)",
                  "base_dn": "Base DN / OU", "search_filter": "LDAP-фильтр (необязательно)", "enabled": "Подключение включено",
                  "auto_sync": "Автоматическая синхронизация после подтверждённого импорта"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        provider = self.data.get("provider", self.instance.provider or "ad")
        mapping = {**default_mapping(provider), **self.instance.attribute_map}
        self.fields["provider"].widget.attrs["data-directory-mappings"] = json.dumps(
            {key: default_mapping(key) for key, _ in PROVIDERS})
        self.fields["protocol"].widget.attrs["data-directory-protocol"] = "1"
        labels = {"id": "Стабильный ID", "name": "ФИО", "department": "Подразделение", "mail": "Email",
                  "aliases": "Алиасы", "position": "Должность", "login": "Логин", "phone": "Телефон",
                  "organization": "Организация", "manager": "Руководитель"}
        for key in ATTRIBUTE_KEYS:
            self.fields["attribute_" + key] = forms.CharField(label="LDAP: " + labels[key], required=False,
                max_length=81, initial=mapping[key], help_text="Пусто — стандартный атрибут выбранного типа.")

    def clean_host(self):
        value = self.cleaned_data["host"].strip().rstrip(".")
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            try:
                value = value.encode("idna").decode("ascii").lower()
            except UnicodeError:
                raise forms.ValidationError("Укажите DNS-имя или IP сервера.") from None
            if len(value) > 253 or not all(HOST_LABEL.fullmatch(part) for part in value.split(".")):
                raise forms.ValidationError("Укажите DNS-имя или IP сервера без URL.")
            return value

    def clean_ca_pem(self):
        pem = self.cleaned_data["ca_pem"].strip()
        if pem:
            if "PRIVATE KEY" in pem:
                raise forms.ValidationError("Здесь нужен только публичный сертификат CA, без закрытого ключа.")
            try:
                ssl.create_default_context(cadata=pem)
            except (ssl.SSLError, ValueError):
                raise forms.ValidationError("Не удалось прочитать сертификат CA в формате PEM.") from None
        return pem

    def clean_attribute_map(self):
        # Explicit fields take precedence; preserve old API submissions.
        mapping = {key: self.data.get("attribute_" + key, "").strip() for key in ATTRIBUTE_KEYS
                   if self.data.get("attribute_" + key, "").strip()}
        mapping = mapping or self.cleaned_data.get("attribute_map") or {}
        if not isinstance(mapping, dict) or set(mapping) - set(ATTRIBUTE_KEYS):
            raise forms.ValidationError("Допустимы только перечисленные поля.")
        forbidden = {"userpassword", "unicodepwd", "supplementalcredentials", "ms-mcs-admpwd", "mslaps-password"}
        for attr in mapping.values():
            if not isinstance(attr, str) or (attr and (not ATTR_NAME.fullmatch(attr) or attr.lower() in forbidden)):
                raise forms.ValidationError("Недопустимый LDAP-атрибут.")
        return mapping

    def clean(self):
        values = super().clean()
        if not self.instance.encrypted_password and not values.get("password"):
            self.add_error("password", "Укажите пароль.")
        if values.get("protocol") == "ldap" and not values.get("allow_plain"):
            self.add_error("allow_plain", "Подтвердите использование LDAP без шифрования.")
        if values.get("protocol") == "ldap" and values.get("ca_pem"):
            self.add_error("ca_pem", "CA применяется только к защищённому соединению.")
        mapping = {**default_mapping(values.get("provider", "ad")), **(values.get("attribute_map") or {})}
        if not all(mapping.get(key) for key in ("id", "name", "mail")):
            self.add_error("attribute_map", "Укажите стабильный идентификатор, имя и атрибут email.")
        user_filter = values.get("search_filter", "").strip()
        if user_filter and not (user_filter.startswith("(") and user_filter.endswith(")")):
            self.add_error("search_filter", "LDAP-фильтр должен быть выражением в скобках.")
        return values


def source_config(source):
    return DirectoryConfig(source=str(source.pk), host=source.host, base_dn=source.base_dn,
                           bind_dn=source.bind_dn, password=decrypt_password(source.encrypted_password), ca_file="",
                           provider=source.provider, protocol=source.protocol, port=source.port, ca_pem=source.ca_pem,
                           search_filter=source.search_filter, attribute_map=source.attribute_map,
                           revision=source.revision)


@transaction.atomic
def save_source(form, actor):
    # Revalidate existing profile under its row lock; never expose or overwrite
    # a saved encrypted password with an empty password field.
    old = DirectorySource.objects.select_for_update().filter(pk=form.instance.pk).first()
    row = form.save(commit=False)
    if old and old.employees.exists():
        old_id = {**default_mapping(old.provider), **old.attribute_map}["id"]
        new_id = {**default_mapping(row.provider), **row.attribute_map}["id"]
        if old.provider != row.provider or old_id.lower() != new_id.lower():
            raise DirectoryError("После импорта нельзя менять тип каталога или стабильный идентификатор. Создайте новый источник.")
    if old and not form.cleaned_data["password"] and any(
            getattr(old, field) != getattr(row, field) for field in ("host", "port", "protocol", "bind_dn", "ca_pem")):
        raise DirectoryError("При изменении сервера, транспорта или учётной записи введите пароль заново.")
    if form.cleaned_data["password"]:
        row.encrypted_password = encrypt_password(form.cleaned_data["password"])
    elif old:
        row.encrypted_password = encrypt_password(decrypt_password(old.encrypted_password))
    else:
        raise DirectoryError("Введите пароль.")
    if old:
        row.revision = old.revision + 1
        row.last_success = None  # confirm a changed connection before auto-sync
        row.last_attempt = None
        row.last_result = {}
    row.save()
    Audit.objects.create(actor=actor, action="directory_source_save", target=str(row.pk),
                         details={"protocol": row.protocol, "provider": row.provider, "enabled": row.enabled})
    return row


def record_run(source, status, summary):
    now = timezone.now()
    fields = {"last_attempt": now, "last_result": {"status": status, **summary}}
    if status == "ok":
        fields["last_success"] = now
    updated = DirectorySource.objects.filter(pk=source.pk, revision=source.revision).update(**fields)
    if updated:
        DirectorySyncRun.objects.create(source=source, status=status, summary=summary)


def due_source(now=None):
    now = now or timezone.now()
    for source in DirectorySource.objects.filter(enabled=True, auto_sync=True, last_success__isnull=False).order_by("last_attempt", "pk"):
        if (source.last_attempt or source.last_success) + timedelta(minutes=source.interval_minutes) <= now:
            return source
    return None


@transaction.atomic
def adopt_local(actor):
    """Explicitly preserve the legacy namespace and its existing identity links."""
    from pathlib import Path
    from records.ad_client import load_config
    from records.models import DirectoryEmployee

    config = load_config()
    if config is None:
        raise DirectoryError("Локальная конфигурация отсутствует.")
    from records.directory_jobs import busy
    from records.models import Setting
    Setting.objects.get_or_create(pk="directory_local_operation", defaults={"value": {}})
    Setting.objects.select_for_update().get(pk="directory_local_operation")
    if busy(None):
        raise DirectoryError("Дождитесь завершения операции локального источника.")
    if DirectorySource.objects.filter(pk=config.source).exists():
        raise DirectoryError("Локальный источник уже подключён.")
    try:
        with Path(config.ca_file).open(encoding="utf-8") as stream:
            ca = stream.read(65537)
        if len(ca) > 65536:
            raise ValueError()
        ssl.create_default_context(cadata=ca)
    except (OSError, ValueError, ssl.SSLError):
        raise DirectoryError("Не удалось прочитать публичный CA локального источника.") from None
    source = DirectorySource.objects.create(id=config.source, name="Локальный AD", host=config.host,
        protocol=config.protocol, port=config.port, bind_dn=config.bind_dn, base_dn=config.base_dn,
        ca_pem=ca, encrypted_password=encrypt_password(config.password), auto_sync=False)
    DirectoryEmployee.objects.filter(source__isnull=True, source_key__startswith=config.source + ":").update(source=source)
    Audit.objects.create(actor=actor, action="directory_source_adopt", target=str(source.pk))
    return source
