"""Administrator-only SMTP BCC intake settings and collector status."""
import time

from django import forms
from django.conf import settings
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from pipeline.smtp_config import CONFIG_KEY, STATUS_KEY, STATUS_TTL, MIB, configuration, defaults, parse_networks, validate
from records.models import Audit, MailEvent, Setting
from records.operations import admin_access


class IntakeForm(forms.Form):
    internal_domains = forms.CharField(required=False, max_length=8192,
        widget=forms.Textarea(attrs={'rows': 3}), label='Внутренние почтовые домены',
        help_text='Через запятую или с новой строки; поддомены включены. Внешний отправитель → внутренний получатель: входящее; внутренний → внешний: исходящее; только внутренние: внутреннее. При смешанных адресатах приоритет у исходящего. Пусто: направление неизвестно. Применяется к новым оценкам, историю не меняет.')

    def clean_internal_domains(self):
        from pipeline.smtp_config import parse_domains
        try:
            return parse_domains(self.cleaned_data['internal_domains'])
        except ValueError as exc:
            raise forms.ValidationError('Укажите домены без URL, адресов ящиков и масок.') from exc

    enabled = forms.BooleanField(required=False, label="Разрешить приём SMTP")
    networks = forms.CharField(required=False, max_length=8192, widget=forms.Textarea(attrs={"rows": 4}),
        label="Разрешённые IP-адреса и подсети", help_text="Один адрес или CIDR на строку или через запятую.")
    max_bytes = forms.IntegerField(min_value=1, label="Максимальный размер письма, байт",
        help_text="50 МиБ = 52428800 байт. Не выше общего лимита MICE.")
    starttls = forms.BooleanField(required=False, label="Требовать STARTTLS",
        help_text="При включении незашифрованные письма не принимаются. Требуются сертификат и ключ на сервере.")

    def clean_networks(self):
        try:
            return ", ".join(map(str, parse_networks(self.cleaned_data["networks"])))
        except ValueError as exc:
            raise forms.ValidationError("Укажите допустимые IP/CIDR (не все адреса сети Интернет).") from exc

    def clean(self):
        data = super().clean()
        if not self.errors:
            try:
                return validate(data)
            except ValueError as exc:
                raise forms.ValidationError("Для включённого приёма нужны доверенные IP; размер не должен превышать общий лимит.") from exc
        return data


@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    invalid = False
    try:
        initial = configuration()
    except ValueError:
        initial = defaults()
        initial["enabled"] = False
        invalid = True
    form = IntakeForm(request.POST if request.method == "POST" else None, initial=initial)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            Setting.objects.update_or_create(pk=CONFIG_KEY, defaults={"value": form.cleaned_data})
            Audit.objects.create(actor=request.user.pk, action="smtp_intake_configuration",
                target=CONFIG_KEY, details=form.cleaned_data)
        return redirect("smtp-settings-page")
    row = Setting.objects.filter(pk=STATUS_KEY).first()
    state = row.value if row and isinstance(row.value, dict) else {}
    stamp = state.get("at")
    online = isinstance(stamp, (int, float)) and 0 <= time.time() - stamp <= STATUS_TTL
    events = MailEvent.objects.filter(source="smtp")
    from pipeline.rejections import smtp_rejections
    rejected = smtp_rejections()
    response = render(request, "records/smtp_settings.html", {
        "form": form, "invalid": invalid, "configured": initial, "online": online,
        "collector": state if online else {}, "accepted": events.count(),
        "last_accepted": events.order_by("-created_at").values_list("created_at", flat=True).first(),
        "rejected_size": rejected.count(),
        "last_rejected": rejected.order_by("-created_at").values_list("created_at", flat=True).first(),
        "published_host": settings.MICE_SMTP_PUBLISHED_HOST,
        "published_port": settings.MICE_SMTP_PUBLISHED_PORT,
        "limit_mib": settings.MICE_MAX_MESSAGE_BYTES / MIB,
    })
    response["Cache-Control"] = "no-store"
    return response
