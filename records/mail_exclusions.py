"""Administrative management of DLP exceptions, with audit and explicit scope."""
from uuid import uuid4

from django import forms
from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from pipeline.mail_exclusions import KEY, PEERS_KEY, MAX_RULES, normalized_target, trusted_peers
from records.models import Audit, Message, Setting
from records.operations import admin_access

ROLES = [("sender", "Отправитель"), ("recipient", "Получатель")]


class ExclusionForm(forms.Form):
    role = forms.ChoiceField(choices=ROLES, label="Кого исключить")
    target = forms.CharField(max_length=320, label="Адрес или домен")
    comment = forms.CharField(max_length=240, required=False, label="Комментарий")
    enabled = forms.BooleanField(required=False, label="Активно")

    def __init__(self, *args, **kwargs):
        # The controls occupy separate cells. Their form lives in the actions cell.
        editing = (kwargs.get("initial") or {}).get("id")
        self.form_id = "exclusion-edit" if editing else "exclusion-add"
        super().__init__(*args, auto_id=self.form_id + "-%s", **kwargs)
        for field in self.fields.values():
            field.widget.attrs.update({"form": self.form_id, "aria-label": field.label})
        self.fields["target"].widget.attrs.update({"placeholder": "Адрес или домен", "data-exclusion-target": ""})
        self.fields["comment"].widget.attrs["placeholder"] = "Комментарий"
        self.fields["enabled"].widget.attrs["role"] = "switch"

    @property
    def kind(self):
        target = (self["target"].value() or "").strip()
        if not target:
            return ""
        return "address" if "@" in target else "domain"

    def clean(self):
        data = super().clean()
        if "target" in data:
            data["kind"] = self.kind
            try:
                data["target"] = normalized_target(data["kind"], data["target"])
            except ValueError:
                self.add_error("target", "Укажите точный адрес или домен без масок.")
        return data


def _rules(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


@transaction.atomic
def _save(actor, action, changes=(), rule_id=""):
    stored, _ = Setting.objects.select_for_update().get_or_create(pk=KEY, defaults={"value": []})
    rows = _rules(stored.value)
    old = next((row for row in rows if row.get("id") == rule_id), None)
    if action in {"edit", "delete", "toggle"} and old is None:
        raise ValueError("Правило не найдено.")
    if action == "delete":
        rows.remove(old)
        details = {"before": old}
    elif action == "toggle":
        new = {**old, "enabled": old.get("enabled") is not True}
        rows[rows.index(old)] = new
        details = {"before": old, "after": new}
    else:
        def key(row):
            return row.get("role"), row.get("kind"), row.get("target")

        known = {key(row) for row in rows if row is not old}
        replacements = []
        for change in changes:
            if key(change) in known:
                if action == "bulk":
                    continue
                raise ValueError("Такое исключение уже существует.")
            known.add(key(change))
            replacements.append({**change, "id": old["id"] if old else uuid4().hex})
        if len(known) > MAX_RULES:
            raise ValueError(f"Допускается не более {MAX_RULES} исключений.")
        if old:
            rows[rows.index(old)] = replacements[0]
        else:
            rows.extend(replacements)
        if not replacements:
            return
        details = {"before": old, "after": replacements}
    stored.value = rows
    stored.save(update_fields=["value"])
    Audit.objects.create(actor=actor.pk, action="mail_exclusions_" + action, target=rule_id or KEY, details=details)


@never_cache
@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    rule_id = request.POST.get("rule_id", "") if request.method == "POST" else request.GET.get("edit", "")
    rows = _rules(Setting.objects.filter(pk=KEY).values_list("value", flat=True).first())
    old = next((row for row in rows if row.get("id") == rule_id), None)
    if rule_id and old is None:
        raise Http404
    stored = Setting.objects.filter(pk=PEERS_KEY).first()
    current = stored.value if stored else settings.MICE_MAIL_EXCLUSION_TRUSTED_PEERS
    current = current if isinstance(current, str) else ""
    peer_action = request.POST.get("action") in ("peers", "environment")
    error = ""
    value = current
    if peer_action:
        restore = request.POST["action"] == "environment"
        value = request.POST.get("peers", "").strip()
        peers = trusted_peers(value)
        if not restore and ("peers" not in request.POST or len(value) > 4096 or
                            (value and (not peers or "%" in value))):
            error = "Укажите отдельные IPv4 или IPv6 через запятую, без масок и имён."
        else:
            with transaction.atomic():
                if restore:
                    Setting.objects.filter(pk=PEERS_KEY).delete()
                else:
                    Setting.objects.update_or_create(pk=PEERS_KEY, defaults={
                        "value": ",".join(sorted(map(str, peers)))})
                Audit.objects.create(actor=request.user.pk, action="mail_exclusions_peers",
                                     target=PEERS_KEY, details={"environment": restore,
                                                              "count": len(peers)})
            return redirect("mail-exclusions-page")
    form = ExclusionForm(request.POST if request.method == "POST" and not peer_action else None,
                         initial=old or {"role": "sender"})
    if request.method == "POST" and not peer_action:
        action = request.POST.get("action")
        if (action in {"toggle", "delete"} and rule_id) or (action == "save" and form.is_valid()):
            try:
                _save(request.user, ("edit" if rule_id else "add") if action == "save" else action,
                      (form.cleaned_data,) if action == "save" else (), rule_id=rule_id)
            except ValueError as exc:
                form.add_error(None, str(exc))
            else:
                return redirect("mail-exclusions-page")
        elif action != "save":
            return HttpResponseBadRequest("Неизвестное действие.")
    return render(request, "records/mail_exclusions.html", {
        "add_form": ExclusionForm() if old else form, "edit_form": form if old else None,
        "rows": rows, "editing": old, "configured":
        bool(trusted_peers(current)), "peer_value": value, "peer_error": error, "override": stored is not None,
    })


def _candidates(identifiers):
    grouped = {"sender": set(), "recipient": set()}
    rows = list(Message.objects.filter(pk__in=identifiers).values_list("sender", "recipients"))
    if len(rows) != len(identifiers):
        raise Http404
    for sender, recipients in rows:
        for role, values in (("sender", [sender]), ("recipient", recipients if isinstance(recipients, list) else [])):
            for value in values:
                if not isinstance(value, str):
                    continue
                try:
                    grouped[role].add(normalized_target("address", value))
                except ValueError:
                    continue
                if sum(map(len, grouped.values())) > 200:
                    raise ValueError("Слишком много адресов; выберите меньше писем.")
    return grouped


@never_cache
@require_POST
def from_messages(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    if not request.user.has_perms(["identity.view_originals", "identity.investigate"]):
        return HttpResponseForbidden("Недостаточно прав")
    ids = list(dict.fromkeys(request.POST.getlist("message_ids")))
    if not 1 <= len(ids) <= 50 or any(not value or len(value) > 36 for value in ids):
        return HttpResponseBadRequest("Выберите от 1 до 50 писем.")
    close = reverse("messages-page")
    if query := request.GET.urlencode():
        close += "?" + query
    action = request.POST.get("exclusion_action", "preview")
    if action not in {"preview", "add"}:
        return HttpResponseBadRequest("Неизвестное действие.")
    comment = request.POST.get("comment", "").strip()
    selected = set(request.POST.getlist("addresses"))
    error = ""
    grouped = {"sender": set(), "recipient": set()}
    try:
        grouped = _candidates(ids)
        allowed = {f"{role}:{address}": (role, address) for role, values in grouped.items() for address in values}
        if action == "preview":
            selected = {value for value in allowed if value.startswith("sender:")}
        else:
            if not selected or not selected <= allowed.keys() or len(comment) > 240:
                raise ValueError("Выберите допустимые адреса; комментарий до 240 символов.")
            changes = [
                {"role": allowed[value][0], "kind": "address", "target": allowed[value][1],
                 "comment": comment, "enabled": request.POST.get("enable_now") == "1"}
                for value in sorted(selected)
            ]
            _save(request.user, "bulk", changes)
            return redirect("mail-exclusions-page")
    except ValueError as exc:
        error = str(exc)
    return render(request, "records/mail_exclusions_select.html", {
        "groups": [{"name": label, "options": [
            {"address": address, "value": f"{role}:{address}",
             "checked": f"{role}:{address}" in selected}
            for address in sorted(grouped[role])]} for role, label in ROLES],
        "identifiers": ids, "close_url": close, "post_url": request.get_full_path(),
        "comment": comment, "error": error, "has_candidates": any(grouped.values()),
        "enable_now": action == "preview" or request.POST.get("enable_now") == "1",
    })
