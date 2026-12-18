"""Administrative settings and bounded delivery diagnostics for incident email."""
from hashlib import sha256

from django import forms
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from pipeline.incident_email import DESTINATION, KEY, TEST_KIND, configuration, internal_mailbox
from pipeline.models import WorkItem
from pipeline.services import enqueue
from records.models import Audit, Outbox, Setting
from records.operations import admin_access


class EmailNoticeForm(forms.Form):
    enabled = forms.BooleanField(required=False, label="Уведомлять о новых инцидентах")
    recipient = forms.EmailField(required=False, max_length=254, label="Почтовый ящик службы ИБ",
                                help_text="Один адрес во внутреннем домене из настроек приёма почты.")
    minimum = forms.ChoiceField(choices=[(x, x) for x in ("HIGH", "MEDIUM", "LOW")],
                                label="Минимальная критичность")

    def clean_recipient(self):
        value = self.cleaned_data["recipient"]
        if not value:
            return ""
        try:
            return internal_mailbox(value)
        except (ValueError, KeyError, TypeError):
            raise forms.ValidationError("Укажите почтовый адрес во внутреннем домене.") from None

    def clean(self):
        data = super().clean()
        if data.get("enabled") and data.get("recipient") == "":
            self.add_error("recipient", "Укажите адрес для уведомлений.")
        return data


STATUS_LABELS = {"PENDING": "В очереди", "RUNNING": "Отправляется", "DONE": "Отправлено",
                 "SENT": "Отправлено", "DEAD": "Не доставлено", "CANCELLED": "Отменено"}


def delivery_log():
    notices = list(Outbox.objects.filter(destination__startswith=DESTINATION).order_by("-created_at")[:50])
    keys = [f"notification:{notice.pk}" for notice in notices]
    jobs = {job.deduplication_key: job for job in WorkItem.objects.filter(deduplication_key__in=keys)}
    rows = []
    for notice in notices:
        job = jobs.get(f"notification:{notice.pk}")
        state = job.status if job and notice.status not in {"SENT", "CANCELLED"} else notice.status
        rows.append({"created": notice.created_at, "label": notice.payload.get("incident_number", ""),
                     "recipient": notice.destination.removeprefix(DESTINATION), "state": state,
                     "attempts": job.attempts if job else notice.attempts, "error": job.error if job else ""})
    for job in WorkItem.objects.filter(kind=TEST_KIND).order_by("-created_at")[:20]:
        rows.append({"created": job.created_at, "label": "Тест", "recipient": job.payload.get("recipient"),
                     "state": "CANCELLED" if job.output.get("cancelled") else job.status,
                     "attempts": job.attempts, "error": job.error})
    rows.sort(key=lambda row: row["created"], reverse=True)
    for row in rows:
        row["status_label"] = STATUS_LABELS.get(row["state"], row["state"])
    return rows[:50]


@never_cache
@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    saved = configuration()
    test_error = ""
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save":
            form = EmailNoticeForm(request.POST, initial=saved)
            if form.is_valid():
                with transaction.atomic():
                    Setting.objects.update_or_create(pk=KEY, defaults={"value": form.cleaned_data})
                    Audit.objects.create(actor=request.user.pk, action="incident_email_settings", target=KEY)
                return redirect("incident-email-page")
        elif action == "test":
            form = EmailNoticeForm(initial=saved)
            try:
                recipient = internal_mailbox(saved["recipient"])
            except (ValueError, KeyError, TypeError):
                test_error = "Сначала сохраните внутренний адрес для теста."
            else:
                window = int(timezone.now().timestamp()) // 60
                key = sha256(recipient.encode()).hexdigest()
                with transaction.atomic():
                    job = enqueue(TEST_KIND, {"recipient": recipient},
                                  f"notification:test-email:{key}:{window}", max_attempts=1)
                    Audit.objects.create(actor=request.user.pk, action="incident_email_test", target=str(job.pk))
                return redirect("incident-email-page")
        else:
            return HttpResponseBadRequest("Неизвестное действие.")
    else:
        form = EmailNoticeForm(initial=saved)
    return render(request, "records/incident_email.html",
                  {"form": form, "stored_recipient": saved["recipient"], "test_error": test_error,
                   "delivery_log": delivery_log()}, status=400 if form.errors or test_error else 200)
