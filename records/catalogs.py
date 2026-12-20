"""Employee and email-address catalog with cards, filters and analytics."""
import json
from datetime import timedelta

from django import forms
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.functions import Lower
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from records.communications import (PERIODS, activity, canonical, contacts, correspondents,
                                    edges_for, index_status, page_address_stats, peer_addresses)
from records.models import Address, Audit, DirectoryEmployee, Identity, Incident
from records.operations import admin_access
from records.ui_filters import pagination_query, period_bounds
from records.workspace import access

ADDRESS_KINDS = (("unknown", "Не определён"), ("internal", "Внутренний"), ("external", "Внешний"),
                 ("shared", "Общий ящик"), ("group", "Группа рассылки"), ("service", "Служебный"))
KIND_LABELS = dict(ADDRESS_KINDS)


class EmployeeForm(forms.ModelForm):
    name = forms.CharField(max_length=200, label="ФИО")
    department = forms.CharField(max_length=200, required=False, label="Подразделение")

    class Meta:
        model = Identity
        fields = ["name", "department", "position", "login", "phone", "organization", "manager", "active"]
        labels = {"position": "Должность", "login": "Логин", "phone": "Телефон", "organization": "Организация",
                  "manager": "Руководитель", "active": "Активен"}


class AddressForm(forms.ModelForm):
    email = forms.EmailField(max_length=320, label="Email")
    kind = forms.ChoiceField(choices=ADDRESS_KINDS, label="Тип адреса")

    class Meta:
        model = Address
        fields = ["email", "identity", "kind", "is_primary"]
        labels = {"identity": "Сотрудник", "is_primary": "Основной адрес"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        selected = self.data.get("identity") if self.is_bound else self.instance.identity_id
        self.fields["identity"].queryset = Identity.objects.filter(pk=selected) if selected else Identity.objects.none()
        self.fields["identity"].widget.attrs["data-employee-select"] = reverse("employee-search")
        self.fields["identity"].label_from_instance = lambda row: row.name + (" · " + row.department if row.department else "")
        self.fields["identity"].required = False

    def clean_email(self):
        value = self.cleaned_data["email"].strip().lower()
        if Address.objects.filter(email__iexact=value).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Адрес уже существует")
        return value

    def clean(self):
        data = super().clean()
        if data.get("is_primary") and not data.get("identity"):
            self.add_error("is_primary", "Выберите сотрудника для основного адреса.")
        return data


def terms(params):
    return list(dict.fromkeys(x.strip()[:200] for x in params.getlist("filter")[:12] if x.strip()))


def filtered_rows(kind, params):
    query = params.get("q", "").strip()[:200]
    rows = (Identity.objects.all() if kind != "addresses" else Address.objects.select_related("identity"))
    if kind == "addresses":
        fields = ("email", "identity__name", "identity__department", "identity__position")
    else:
        fields = ("department",) if kind == "departments" else ("name", "department", "position", "login", "organization")
    for term in terms(params) + ([query] if query else []):
        q = Q()
        for field in fields:
            q |= Q(**{field + "__unicode_icontains": term})
        if kind == "employees":
            q |= Q(pk__in=Address.objects.filter(email__unicode_icontains=term).values("identity_id"))
        rows = rows.filter(q)
    if kind == "addresses" and params.get("address_kind") in KIND_LABELS:
        rows = rows.filter(kind=params["address_kind"])
    prefix = "identity__" if kind == "addresses" else ""
    if params.get("status") in {"active", "inactive"}:
        rows = rows.filter(**{prefix + "active": params["status"] == "active"})
    if params.get("source") in {"directory", "manual"}:
        imported = DirectoryEmployee.objects.values("identity_id")
        condition = Q(**{("identity_id" if kind == "addresses" else "pk") + "__in": imported})
        rows = rows.filter(condition if params["source"] == "directory" else ~condition)
    if params.get("department") == "__empty__":
        rows = rows.filter(**{prefix + "department": ""})
    elif params.get("department"):
        rows = rows.filter(**{("identity__department" if kind == "addresses" else "department"): params["department"][:200]})
    if kind == "departments":
        return rows.values("department").annotate(total=Count("pk"), active_total=Count("pk", filter=Q(active=True))).order_by("department")
    return rows.order_by("email" if kind == "addresses" else "name", "pk")


def links(addresses, start, end, peer=()):
    query = QueryDict(mutable=True)
    query.setlist("contact", addresses)
    query.setlist("peer", peer)
    query.update({"range": "custom", "start": start.isoformat(), "end": end.isoformat()})
    return {"messages_url": reverse("messages-page") + "?" + query.urlencode(),
            "incidents_url": reverse("incidents-page") + "?" + query.urlencode() + "&status=&mail_period=1"}


def resolve_peer(value):
    email = canonical(value)
    if not email:
        return "", ()
    matches = list(Address.objects.alias(normalized=Lower("email")).filter(
        normalized=email).select_related("identity")[:2])
    if len(matches) == 1 and matches[0].identity_id:
        person = matches[0].identity
        return person.name, contacts(peer_addresses([person.pk]).values_list("email", flat=True))
    return email, (email,)


def network_data(params, label, emails, start, end, top, more):
    for peer in top:
        peer["messages_url"] = links(emails, start, end, peer["aliases"])["messages_url"]
        if peer["identity_id"] or peer["address_id"]:
            route = "employee-edit" if peer["identity_id"] else "address-edit"
            peer["card"] = reverse(route, args=[peer["identity_id"] or peer["address_id"]]) + "?" + params.urlencode()
    return {"label": label, "emails": emails, "top": top, "more": more}


def network(request, row, kind, start, end, params):
    if not request.user.has_perm("identity.view_originals"):
        return HttpResponseForbidden()
    if not start or not end:
        return HttpResponseBadRequest()
    partial = request.GET.get("card_data") == "1"
    if partial:
        try:
            limit = int(request.GET.get("limit", 10))
        except ValueError:
            return HttpResponseBadRequest()
        if limit not in (10, 20, 50):
            return HttpResponseBadRequest()
        original = (contacts(Address.objects.filter(identity=row).values_list("email", flat=True))
                    if kind == "employees" else contacts([row.email]))
        report = activity(original, start=start, end=end, limit=0 if request.GET.get("focus") else limit)
        activity_html = render_to_string("records/_catalog_activity.html", {
            "report": report, "custom": request.GET.get("range") == "custom",
            "period_start": start, "period_end": end, **links(original, start, end),
        }, request)
    if request.GET.get("focus"):
        label, emails = resolve_peer(request.GET["focus"])
    elif kind == "employees":
        label = row.name
        emails = contacts(Address.objects.filter(identity=row).values_list("email", flat=True))
    else:
        label, emails = row.email, contacts([row.email])
    if not emails:
        return HttpResponseBadRequest()
    if request.GET.get("other"):
        _, aliases = resolve_peer(request.GET["other"])
        peers = [email for email in aliases if email not in emails]
        if not peers:
            return HttpResponseBadRequest()
        rows = edges_for(emails, peer=peers).filter(observed_at__gte=start, observed_at__lt=end)
        counts = rows.aggregate(
            incoming=Count("projection_id", filter=Q(recipient__in=emails), distinct=True),
            outgoing=Count("projection_id", filter=Q(sender__in=emails), distinct=True))
        counts["incidents"] = Incident.objects.filter(message_id__in=rows.values("projection_id")).count()
        return JsonResponse({**counts, **links(emails, start, end, peers)})
    try:
        limit, offset = int(request.GET.get("limit", 10)), int(request.GET.get("offset", 0))
    except ValueError:
        return HttpResponseBadRequest()
    if limit not in (10, 20, 50) or not 0 <= offset < 2**31:
        return HttpResponseBadRequest()
    if partial and not request.GET.get("focus"):
        top, more = report["top"], report["more"]
    else:
        top, more = correspondents(emails, start, end, limit, offset)
    result = network_data(params, label, emails, start, end, top, more)
    if partial:
        result.update(activity=activity_html, query=params.urlencode())
    return JsonResponse(result)


@never_cache
@require_http_methods(["GET"])
def employee_search(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    query = request.GET.get("q", "").strip()[:200]
    rows = Identity.objects.all()
    if query:
        rows = rows.filter(
            Q(name__unicode_icontains=query) | Q(department__unicode_icontains=query) |
            Q(pk__in=Address.objects.filter(email__unicode_icontains=query).values("identity_id")))
    return JsonResponse({"results": [{"id": row.pk, "label": row.name + (" · " + row.department if row.department else "")}
                                     for row in rows.order_by("name", "pk")[:20]]})


@never_cache
@require_http_methods(["GET", "POST"])
def catalog(request, kind, object_id=None):
    admin = request.user.has_perm("identity.administer")
    denied = admin_access(request) if request.method == "POST" or request.GET.get("new") or request.GET.get("edit") else (None if admin else access(request, originals=True))
    if denied is not None:
        return denied
    page_name = {"employees": "employees-page", "addresses": "addresses-page", "departments": "departments-page"}[kind]
    if kind == "departments" and request.method == "POST":
        return redirect(page_name)
    model, form_class = (Identity, EmployeeForm) if kind == "employees" else (Address, AddressForm)
    row = get_object_or_404(model, pk=object_id) if object_id else None
    editing = bool(request.GET.get("edit") or request.GET.get("new") or request.method == "POST")
    form = form_class(request.POST if request.method == "POST" else None, instance=row) if editing else None
    params = request.GET.copy()
    for key in ("new", "edit", "pin"):
        params.pop(key, None)
    if row and request.GET.get("network") and request.method == "GET":
        for key in ("network", "focus", "other", "limit", "offset", "card_data"):
            params.pop(key, None)
        start, end = period_bounds(params)
        if request.GET.get("card_data") == "1":
            if params.get("days") in {str(n) for n in PERIODS} and not params.get("range"):
                end = timezone.now()
                start = end - timedelta(days=int(params["days"]))
            if not start or not end:
                return HttpResponseBadRequest()
            params["range"], params["start"], params["end"] = "custom", start.isoformat(), end.isoformat()
        if start and end and start >= end:
            return HttpResponseBadRequest()
        return network(request, row, kind, start, end, params)
    if request.GET.get("pin") and request.GET.get("q"):
        values = terms(request.GET) + [request.GET["q"].strip()[:200]]
        params.setlist("filter", list(dict.fromkeys(values))[:12])
        params.pop("q", None)
        params.pop("page", None)
        return redirect(reverse(page_name) + "?" + params.urlencode())
    close_url = reverse(page_name) + "?" + params.urlencode()
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                if row:
                    model.objects.select_for_update().get(pk=row.pk)
                row = form.save()
                Audit.objects.create(actor=request.user.pk, action=kind + "_update", target=row.pk)
        except IntegrityError:
            form.add_error(None, "Запись конфликтует с существующей.")
        else:
            return redirect(close_url)

    rows = filtered_rows(kind, params)
    page = Paginator(rows, 50).get_page(params.get("page"))
    can_analytics = request.user.has_perm("identity.view_originals")
    start, end = period_bounds(params)
    if not start or not end or start >= end:
        start, end = None, None
    try:
        days = int(request.GET.get("days", 30))
    except ValueError:
        days = 30
    if days not in PERIODS:
        days = 30
    chips = []
    for value in terms(params):
        without = params.copy()
        without.setlist("filter", [term for term in terms(params) if term != value])
        without.pop("page", None)
        chips.append({"text": value, "href": reverse(page_name) + "?" + without.urlencode()})
    if params.get("department"):
        without = params.copy()
        without.pop("department", None)
        without.pop("page", None)
        chips.append({"text": "Подразделение: " + params["department"], "href": reverse(page_name) + "?" + without.urlencode()})
    stats = page_address_stats(contacts([item.email for item in page]), days=30) if kind == "addresses" and can_analytics else {}
    if kind == "addresses":
        for item in page:
            item.activity = stats.get(canonical(item.email), {})
            item.kind_label = KIND_LABELS.get(item.kind, item.kind)
    if kind == "employees":
        alias_counts = dict(Address.objects.filter(identity_id__in=[item.pk for item in page])
                            .values("identity_id").annotate(n=Count("pk")).values_list("identity_id", "n"))
        for item in page:
            item.alias_count = alias_counts.get(item.pk, 0)
    context = {"kind": kind, "form": form, "query": params.get("q", ""), "page_name": page_name,
               "editing_row": row if editing else None, "card_row": row if not editing else None,
               "close_url": close_url, "chips": chips, "filters": terms(params), "admin": admin,
               "can_analytics": can_analytics, "address_kinds": ADDRESS_KINDS, "address_kind": params.get("address_kind", ""),
               "department": params.get("department", ""), "page": page,
                "status_filter": params.get("status", ""), "source_filter": params.get("source", ""),
                "start": params.get("start", ""), "end": params.get("end", ""),
                "index_status": index_status() if can_analytics else None,
               "pagination_query": pagination_query(params), "list_query": params.urlencode()}
    if row and not editing:
        aliases = list(Address.objects.filter(identity=row if kind == "employees" else row.identity).order_by("-is_primary", "email")) if (kind == "employees" or row.identity_id) else []
        emails = contacts([item.email for item in aliases]) if kind == "employees" else contacts([row.email])
        detail = params.copy()
        for key in ("days", "range", "start", "end", "start_offset", "end_offset"):
            detail.pop(key, None)
        custom = bool(start and end)
        end = end or timezone.now()
        start = start or end - timedelta(days=days)
        frozen = params.copy()
        frozen["range"], frozen["start"], frozen["end"] = "custom", start.isoformat(), end.isoformat()
        context.update(aliases=aliases, days=None if custom else days, periods=PERIODS, detail_params=detail.urlencode(),
                       card_params=params.urlencode(), graph_query=frozen.urlencode(), custom=custom,
                       period_start=start, period_end=end)
        if kind == "addresses":
            row.kind_label = KIND_LABELS.get(row.kind, row.kind)
        if can_analytics:
            from records.ueba_views import catalog_profile
            context["ueba_profile"] = catalog_profile(identity=row if kind == "employees" else None,
                                                      email=row.email if kind == "addresses" else "")
        if can_analytics and emails:
            report = activity(emails, days, start=start, end=end, index=context["index_status"])
            label = row.name if kind == "employees" else row.email
            context["network_json"] = json.dumps(network_data(frozen, label, emails, start, end, report["top"], report["more"]), ensure_ascii=False)
            context.update(report=report, **links(emails, start, end))
    return render(request, "records/catalog.html", context, status=400 if request.method == "POST" else 200)
