import json

from django.contrib.auth import authenticate, login, logout
from django.http import JsonResponse
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from identity.accounts import AccountError, save_account
from identity.models import User
from records.models import Audit, Setting


@require_http_methods(["GET", "POST"])
def login_page(request):
    if request.user.is_authenticated:
        return redirect("overview-page")
    error = ""
    if request.method == "POST":
        username, password = request.POST.get("username", ""), request.POST.get("password", "")
        user = (
            authenticate(request, username=username, password=password)
            if len(username) <= 128 and len(password) <= 1024
            else None
        )
        if user:
            login(request, user)
            request.session["mice_access_version"] = user.access_version
            Audit.objects.create(actor=user.pk, action="login", target=user.pk)
            return redirect("overview-page")
        error = "Неверные учётные данные"
    return render(request, "identity/login.html", {"error": error})


@require_POST
def logout_page(request):
    logout(request)
    return redirect("login-page")


@require_http_methods(["GET", "POST"])
def users_page(request):
    if not request.user.is_authenticated:
        return redirect("login-page")
    if not request.user.has_perm("identity.administer"):
        return render(request, "identity/access.html", status=403)
    error, editing = "", None
    if request.method == "POST":
        identifier = request.POST.get("id") or None
        body = {
            "username": request.POST.get("username", ""),
            "role": request.POST.get("role", ""),
            "enabled": "enabled" in request.POST,
            "originals": "originals" in request.POST,
        }
        if request.POST.get("password"):
            body["password"] = request.POST["password"]
        try:
            save_account(request.user, body, identifier, revoke=request.POST.get("action") == "revoke")
            return redirect("users-page")
        except AccountError as exc:
            error = str(exc)
            editing = {**body, "id": identifier}
    elif request.GET.get("edit"):
        row = User.objects.filter(pk=request.GET["edit"]).first()
        if row:
            editing = {
                "id": row.pk,
                "username": row.username,
                "role": row.role,
                "enabled": row.is_active,
                "originals": row.originals,
            }
    elif request.GET.get("new"):
        editing = {"role": "analyst", "enabled": True, "originals": True}
    return render(
        request,
        "identity/users.html",
        {
            "users": User.objects.order_by("username"),
            "editing": editing,
            "show_editor": editing is not None,
            "error": error,
        },
    )


def _valid_table_widths(value):
    """Only allow stable table identifiers and bounded pixel widths."""
    if not isinstance(value, dict) or len(value) > 16:
        return False
    return all(
        isinstance(key, str) and key.isascii() and key.replace("-", "").replace("_", "").isalnum()
        and isinstance(width, int) and not isinstance(width, bool) and 60 <= width <= 1600
        for key, width in value.items()
    )


@require_http_methods(["GET", "POST"])
def preferences(request):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Требуется вход"}, status=401)
    key = "ui:" + request.user.pk
    if request.method == "POST":
        theme = request.POST.get("theme")
        table = request.POST.get("table")
        if theme is not None and table is not None:
            return JsonResponse({"detail": "Недопустимая комбинация"}, status=400)
        if theme is not None and theme not in {"light", "dark", "system"}:
            return JsonResponse({"detail": "Неизвестная тема"}, status=400)
        if theme is None and table not in {"messages", "incidents"}:
            return JsonResponse({"detail": "Неизвестная таблица"}, status=400)
        if table:
            try:
                widths = json.loads(request.POST.get("widths", ""))
            except (TypeError, ValueError):
                return JsonResponse({"detail": "Некорректная ширина столбцов"}, status=400)
            if not _valid_table_widths(widths):
                return JsonResponse({"detail": "Некорректная ширина столбцов"}, status=400)
        with transaction.atomic():
            row, _ = Setting.objects.select_for_update().get_or_create(pk=key, defaults={"value": {}})
            value = dict(row.value) if isinstance(row.value, dict) else {}
            if theme is not None:
                value["theme"] = theme
            else:
                tables = dict(value.get("table_widths", {}))
                tables[table] = widths
                value["table_widths"] = tables
            row.value = value
            row.save(update_fields=["value"])
    else:
        row = Setting.objects.filter(pk=key).first()
        value = row.value if row and isinstance(row.value, dict) else {}
    return JsonResponse({"theme": value.get("theme", "system"),
                         "table_widths": value.get("table_widths", {})})
