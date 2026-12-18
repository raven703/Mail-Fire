"""Explicit Active Directory preview and atomic import into employee catalog."""
from collections import Counter, defaultdict
from dataclasses import asdict
import hashlib
import json

from django.core import signing
from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Lower
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from records.ad_client import DirectoryError, load_config, read_directory
from records.models import Address, Audit, DirectoryEmployee, Identity, Setting
from records.operations import admin_access

STATUS_KEY = "ad_directory_import_status"
SIGNING_SALT = "mice.ad_directory.preview"
PREVIEW_SECONDS = 600


def build_plan(people, existing, known_addresses):
    """Pure deterministic plan. Existing identities or conflicting links are never reassigned."""
    total_claims = Counter(alias for person in people for alias in person.addresses)
    plan = []
    for person in people:
        identity = existing.get(person.key)
        rows = []
        for alias in person.addresses:
            candidates = known_addresses.get(alias, [])
            address = candidates[0] if len(candidates) == 1 else None
            if (total_claims[alias] != 1 or len(candidates) > 1
                    or (address and address["kind"] not in {"unknown", "internal"})):
                action = "conflict"
            elif not address:
                action = "create"
            elif not address["identity_id"]:
                action = "attach"
            elif identity and address["identity_id"] == identity["id"]:
                action = "unchanged"
            else:
                action = "conflict"
            rows.append({"email": alias, "action": action, "address": address, "matches": len(candidates)})
        if identity:
            changed = identity["name"] != person.name or identity["department"] != person.department
            action = "update" if changed else "unchanged"
        else:
            action = "create" if any(row["action"] != "conflict" for row in rows) else "conflict"
        plan.append({"person": asdict(person), "identity": identity, "action": action, "addresses": rows})
    return plan


def read_plan(people, *, lock=False):
    keys = [person.key for person in people]
    bindings = DirectoryEmployee.objects.filter(pk__in=keys).order_by("pk")
    if lock:
        bindings = bindings.select_for_update()
    mapping = dict(bindings.values_list("pk", "identity_id"))
    identities = Identity.objects.filter(pk__in=mapping.values()).order_by("pk")
    if lock:
        identities = identities.select_for_update()
    by_id = {row["id"]: row for row in identities.values("id", "name", "department")}
    existing = {key: by_id[identity_id] for key, identity_id in mapping.items()}
    emails = {email for person in people for email in person.addresses}
    addresses = Address.objects.annotate(canonical=Lower("email")).filter(canonical__in=emails).order_by("pk")
    if lock:
        addresses = addresses.select_for_update()
    known = defaultdict(list)
    for row in addresses.values("id", "identity_id", "kind", "email", "canonical"):
        known[row["canonical"]].append(row)
    return build_plan(people, existing, known)


def fingerprint(config, plan):
    # Bind approval to the directory namespace, endpoint, scope and exact plan.
    value = [config.source, config.host, config.base_dn, plan]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def summarize(plan):
    employees = Counter(row["action"] for row in plan)
    addresses = Counter(row["action"] for person in plan for row in person["addresses"])
    return {
        "employees_added": employees["create"], "employees_updated": employees["update"],
        "addresses_added": addresses["create"] + addresses["attach"],
        "conflicts": addresses["conflict"],
    }


@transaction.atomic
def apply_plan(config, people, expected, actor):
    # Serialize AD imports. Row locks protect inspected mappings from UI edits.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('mice-ad-directory-import'))")
    plan = read_plan(people, lock=True)
    if fingerprint(config, plan) != expected:
        raise DirectoryError("Справочник изменился. Выполните предварительный просмотр снова.")
    for row in plan:
        person = row["person"]
        if row["action"] == "conflict":
            continue
        if row["action"] == "create":
            identity = Identity.objects.create(name=person["name"], department=person["department"])
            DirectoryEmployee.objects.create(source_key=person["key"], identity=identity)
            identity_id = identity.pk
        else:
            identity_id = row["identity"]["id"]
            if row["action"] == "update":
                Identity.objects.filter(pk=identity_id).update(name=person["name"], department=person["department"])
        for address in row["addresses"]:
            if address["action"] == "create":
                Address.objects.create(email=address["email"], identity_id=identity_id, kind="internal")
            elif address["action"] == "attach":
                Address.objects.filter(pk=address["address"]["id"], identity_id__isnull=True).update(identity_id=identity_id)
    summary = summarize(plan)
    Setting.objects.update_or_create(pk=STATUS_KEY, defaults={
        "value": {"time": timezone.localtime().strftime("%d.%m.%Y %H:%M:%S %Z"), **summary},
    })
    Audit.objects.create(actor=actor, action="ad_directory_import", target="directory", details=summary)


def visible_changes(plan):
    """Preview changed people and aliases; include existing owner for conflicts only as a state."""
    labels = {"create": "Добавить", "update": "Обновить", "attach": "Связать",
              "conflict": "Конфликт — пропустить", "unchanged": "Без изменений"}
    for row in plan:
        addresses = [{"email": item["email"], "label": labels[item["action"]]}
                     for item in row["addresses"] if item["action"] != "unchanged"]
        if row["action"] != "unchanged" or addresses:
            yield {"name": row["person"]["name"], "department": row["person"]["department"],
                   "label": labels[row["action"]], "addresses": addresses}


@never_cache
@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    error, config, preview, token = "", None, None, ""
    action = request.POST.get("action", "")
    try:
        config = load_config()
        if request.method == "POST":
            if config is None:
                raise DirectoryError("Сначала настройте подключение LDAPS в конфигурации сервера.")
            if action == "apply":
                try:
                    value = signing.loads(request.POST.get("preview_token", ""), salt=SIGNING_SALT,
                                          max_age=PREVIEW_SECONDS)
                    if value["actor"] != str(request.user.pk):
                        raise signing.BadSignature()
                except (signing.BadSignature, KeyError, TypeError):
                    raise DirectoryError("Предварительный просмотр истёк. Выполните его снова.") from None
                apply_plan(config, read_directory(config), value["digest"], request.user.pk)
                return redirect("ad-directory-page")
            if action != "preview":
                raise DirectoryError("Неизвестное действие.")
            plan = read_plan(read_directory(config))
            preview = {"summary": summarize(plan), "people": list(visible_changes(plan))}
            if preview["people"] and any(preview["summary"][key] for key in
                                        ("employees_added", "employees_updated", "addresses_added")):
                token = signing.dumps({"actor": str(request.user.pk), "digest": fingerprint(config, plan)},
                                      salt=SIGNING_SALT)
    except DirectoryError as exc:
        error = str(exc)
    except IntegrityError:
        error = "Записи изменились во время импорта. Выполните предварительный просмотр снова."
    return render(request, "records/ad_directory.html", {
        "connected_config": bool(config), "error": error, "preview": preview, "preview_token": token,
        "last_import": Setting.objects.filter(pk=STATUS_KEY).values_list("value", flat=True).first(),
    }, status=400 if error and request.method == "POST" else 200)
