"""Explicit Active Directory preview and atomic import into employee catalog."""
from collections import Counter, defaultdict
from dataclasses import asdict
import hashlib
import json

from django.core import signing
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import Count
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.decorators.debug import sensitive_post_parameters

from records.ad_client import DirectoryError, load_config, read_directory
from records.models import Address, Audit, DirectoryEmployee, DirectorySource, Identity, Setting
from records.directory_sources import SourceForm, record_run, save_source, source_config
from records.operations import admin_access

STATUS_KEY = "ad_directory_import_status"
SIGNING_SALT = "mice.ad_directory.preview"
PREVIEW_SECONDS = 600
PROFILE_FIELDS = ("name", "department", "position", "login", "phone", "organization", "manager", "active")



def build_plan(people, existing, known_addresses):
    """Pure deterministic plan. Existing identities or conflicting links are never reassigned."""
    total_claims = Counter(alias for person in people for alias in person.addresses)
    plan = []
    for person in people:
        identity = existing.get(person.key)
        profile = asdict(person)
        if identity:
            # Missing optional LDAP attributes must not erase manual enrichment.
            for field in ("position", "login", "phone", "organization", "manager"):
                if not profile[field]:
                    profile[field] = identity.get(field, "")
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
            changed = any(identity.get(field, profile[field]) != profile[field] for field in PROFILE_FIELDS)
            action = "update" if changed else "unchanged"
        else:
            action = "create" if not rows or any(row["action"] != "conflict" for row in rows) else "conflict"
        plan.append({"person": profile, "identity": identity, "action": action, "addresses": rows})
    return plan


def read_plan(people, *, lock=False, source=None):
    keys = [person.key for person in people]
    bindings = DirectoryEmployee.objects.filter(pk__in=keys).order_by("pk")
    if lock:
        bindings = bindings.select_for_update()
    mapping = dict(bindings.values_list("pk", "identity_id"))
    identities = Identity.objects.filter(pk__in=mapping.values()).order_by("pk")
    if lock:
        identities = identities.select_for_update()
    by_id = {row["id"]: row for row in identities.values("id", *PROFILE_FIELDS)}
    existing = {key: by_id[identity_id] for key, identity_id in mapping.items()}
    emails = {email for person in people for email in person.addresses}
    addresses = Address.objects.annotate(canonical=Lower("email")).filter(canonical__in=emails).order_by("pk")
    if lock:
        addresses = addresses.select_for_update()
    known = defaultdict(list)
    for row in addresses.values("id", "identity_id", "kind", "email", "canonical", "is_primary"):
        known[row["canonical"]].append(row)
    plan = build_plan(people, existing, known)
    if source:
        missing = DirectoryEmployee.objects.filter(source_id=source, active=True).exclude(pk__in=keys).order_by("pk")
        if lock:
            missing = missing.select_for_update()
        missing = list(missing.values("pk", "identity_id", "identity__name", "identity__department"))
        if missing and not people:
            raise DirectoryError("Каталог вернул пустой результат при наличии ранее импортированных сотрудников. Импорт отменён.")
        for row in missing:
            plan.append({"person": {"key": row["pk"], "name": row["identity__name"],
                                    "department": row["identity__department"], "active": False},
                         "identity": {"id": row["identity_id"]}, "addresses": [], "action": "deactivate"})
    return plan


def fingerprint(config, plan):
    # Bind approval to the directory namespace, endpoint, scope and exact plan.
    value = [config.source, config.host, config.base_dn, config.provider, config.protocol, config.port,
             config.search_filter, config.attribute_map, config.revision, plan]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def summarize(plan):
    employees = Counter(row["action"] for row in plan)
    addresses = Counter(row["action"] for person in plan for row in person["addresses"])
    result = {
        "employees_added": employees["create"], "employees_updated": employees["update"],
        "addresses_added": addresses["create"] + addresses["attach"],
        "conflicts": addresses["conflict"],
    }
    if employees["deactivate"]:
        result["employees_deactivated"] = employees["deactivate"]
    return result


@transaction.atomic
def apply_plan(config, people, expected, actor):
    # Serialize AD imports. Row locks protect inspected mappings from UI edits.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('mice-ad-directory-import'))")
    plan = read_plan(people, lock=True, source=config.source if config.revision else None)
    if fingerprint(config, plan) != expected:
        raise DirectoryError("Справочник изменился. Выполните предварительный просмотр снова.")
    source = None
    if config.revision:
        source = DirectorySource.objects.select_for_update().filter(pk=config.source, enabled=True,
                                                                      revision=config.revision).first()
        if source is None:
            raise DirectoryError("Настройки источника изменились. Повторите предварительный просмотр.")
    now = timezone.now()
    created, changed, bindings, addresses, attaches = [], [], [], [], []
    for row in plan:
        person = row["person"]
        if row["action"] == "conflict":
            continue
        if row["action"] == "deactivate":
            continue
        data = {field: person[field] for field in PROFILE_FIELDS}
        if row["action"] == "create":
            identity = Identity(**data)
            created.append(identity)
            bindings.append(DirectoryEmployee(source_key=person["key"], identity=identity, source=source,
                                               active=person["active"], last_seen=now))
            identity_id = identity.pk
        else:
            identity_id = row["identity"]["id"]
            if row["action"] == "update":
                changed.append(Identity(pk=identity_id, **data))
        for address in row["addresses"]:
            if address["action"] == "create":
                addresses.append(Address(email=address["email"], identity_id=identity_id, kind="internal"))
            elif address["action"] == "attach":
                attaches.append(Address(pk=address["address"]["id"], identity_id=identity_id, kind="internal"))
    Identity.objects.bulk_create(created, batch_size=500)
    Identity.objects.bulk_update(changed, PROFILE_FIELDS, batch_size=500)
    DirectoryEmployee.objects.bulk_create(bindings, batch_size=500)
    Address.objects.bulk_create(addresses, batch_size=500)
    Address.objects.bulk_update(attaches, ["identity_id", "kind"], batch_size=500)
    if source:
        missing = [row for row in plan if row["action"] == "deactivate"]
        if missing:
            Identity.objects.filter(pk__in=[row["identity"]["id"] for row in missing]).update(active=False)
            DirectoryEmployee.objects.filter(pk__in=[row["person"]["key"] for row in missing]).update(active=False)
        present = {row["person"]["key"]: row["person"] for row in plan if row["action"] not in {"conflict", "deactivate"}}
        linked = list(DirectoryEmployee.objects.filter(pk__in=present).select_for_update())
        for binding in linked:
            person = present[binding.pk]
            binding.source, binding.active, binding.last_seen = source, person["active"], now
        DirectoryEmployee.objects.bulk_update(linked, ["source", "active", "last_seen"], batch_size=500)
        wanted_primary = {binding.identity_id: present[binding.pk]["primary"] for binding in linked
                          if present[binding.pk]["primary"]}
        # Keep manually selected primary addresses; never reassign conflicting owners.
        existing_primary = set(Address.objects.filter(identity_id__in=wanted_primary, is_primary=True)
                               .values_list("identity_id", flat=True))
        primary_candidates = list(Address.objects.filter(email__in=wanted_primary.values(), identity_id__in=wanted_primary)
                                  .select_for_update())
        accepted = []
        for address in primary_candidates:
            if address.identity_id not in existing_primary and wanted_primary[address.identity_id] == address.email:
                address.is_primary = True
                existing_primary.add(address.identity_id)
                accepted.append(address)
        Address.objects.bulk_update(accepted, ["is_primary"], batch_size=500)
    summary = summarize(plan)
    Setting.objects.update_or_create(pk=STATUS_KEY, defaults={
        "value": {"time": timezone.now().strftime("%d.%m.%Y %H:%M:%S UTC"), **summary},
    })
    Audit.objects.create(actor=actor, action="ad_directory_import", target=config.source if source else "directory", details=summary)
    if source:
        record_run(source, "ok", summary)
    return summary


def visible_changes(plan):
    """Preview changed people and aliases; include existing owner for conflicts only as a state."""
    labels = {"create": "Добавить", "update": "Обновить", "attach": "Связать",
              "conflict": "Конфликт — пропустить", "unchanged": "Без изменений", "deactivate": "Отметить неактивным"}
    for row in plan:
        addresses = [{"email": item["email"], "label": labels[item["action"]]}
                     for item in row["addresses"] if item["action"] != "unchanged"]
        if row["action"] != "unchanged" or addresses:
            yield {"name": row["person"]["name"], "department": row["person"]["department"],
                   "label": labels[row["action"]], "addresses": addresses}


def source_url(source):
    return reverse("ad-directory-page") + "?source=" + str(source.pk)


@never_cache
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    error, config, preview, token = "", None, None, ""
    action = request.POST.get("action", "")
    source_id = request.GET.get("source") or request.POST.get("source")
    source = None
    if source_id:
        from uuid import UUID
        from django.http import Http404
        try:
            source = get_object_or_404(DirectorySource, pk=UUID(source_id))
        except ValueError:
            raise Http404() from None
    form = None
    editing = bool(request.GET.get("new") or request.GET.get("edit") or action == "save")
    if editing:
        form = SourceForm(request.POST if action == "save" else None, instance=source)
    test_result, operation = None, None
    try:
        if action == "adopt_local":
            from records.directory_sources import adopt_local
            return redirect(source_url(adopt_local(request.user.pk)))
        elif action == "save":
            if form.is_valid():
                saved = save_source(form, request.user.pk)
                return redirect(source_url(saved))
            error = "Проверьте параметры подключения."
        elif request.method == "POST":
            from records.directory_jobs import submit
            operation = submit(source, request.user.pk, action, request.POST.get("preview_token", ""))
            return redirect((source_url(source) if source else reverse("ad-directory-page") + "?local=1") + "&operation=" + str(operation.pk))
        elif not source and not editing:
            config = load_config()
    except DirectoryError as exc:
        error = str(exc)
        if source and action == "apply":
            record_run(source, "error", {"reason": error})
    except IntegrityError:
        error = "Записи изменились во время операции. Выполните предварительный просмотр снова."
    if request.GET.get("operation"):
        from uuid import UUID
        from pipeline.models import WorkItem
        from records.directory_jobs import KIND, SALT, namespace
        try:
            operation = get_object_or_404(WorkItem, pk=UUID(request.GET["operation"]), kind=KIND,
                                         payload__source=namespace(source), payload__actor=str(request.user.pk))
        except ValueError:
            from django.http import Http404
            raise Http404() from None
        if operation.status == WorkItem.Status.DONE:
            error = operation.output.get("reason", error)
            if operation.payload["action"] == "preview" and operation.output.get("digest"):
                preview = {"summary": operation.output["summary"],
                           "people": Paginator(operation.output["people"], 100).get_page(request.GET.get("page"))}
                token = signing.dumps({"job": str(operation.pk)}, salt=SALT)
            elif operation.payload["action"] == "test" and operation.output.get("status") == "ok":
                test_result = operation.output["total"]
    sources = DirectorySource.objects.defer("encrypted_password", "ca_pem").annotate(employee_count=Count("employees")).order_by("name")
    return render(request, "records/ad_directory.html", {
        "sources": sources, "source": source, "form": form, "operation": operation,
        "connected_config": bool(config) if not source else source.enabled,
        "error": error, "preview": preview, "preview_token": token, "test_result": test_result,
        "runs": source.runs.order_by("-created_at")[:20] if source else [],
        "last_import": source.last_result if source else Setting.objects.filter(pk=STATUS_KEY).values_list("value", flat=True).first(),
    }, status=400 if error and request.method == "POST" else 200)
