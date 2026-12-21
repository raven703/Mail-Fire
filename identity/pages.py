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
        return redirect("analytics-page")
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
            return redirect("analytics-page")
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


@require_http_methods(["GET", "POST"])
def preferences(request):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Требуется вход"}, status=401)
    key = "ui:" + request.user.pk
    def normalized(value):
        value = value if isinstance(value, dict) else {}
        theme = value.get("theme")
        scale = value.get("font_scale")
        workspace = value.get("workspace")
        workspace = workspace.copy() if isinstance(workspace, dict) else {}
        for path in ("/messages/", "/incidents/"):
            workspace.pop(path, None)
        return {"theme": theme if theme in ("light", "dark", "system") else "system",
                "font_scale": scale if type(scale) is int and scale in (90, 100, 110, 120, 130) else 100,
                "workspace": workspace}
    if request.method == "POST":
        changes = {}
        if "theme" in request.POST:
            theme = request.POST["theme"]
            if theme not in {"light", "dark", "system"}:
                return JsonResponse({"detail": "Неизвестная тема"}, status=400)
            changes["theme"] = theme
        if "font_scale" in request.POST:
            scale = request.POST["font_scale"]
            if scale not in {"90", "100", "110", "120", "130"}:
                return JsonResponse({"detail": "Недопустимый размер шрифта"}, status=400)
            changes["font_scale"] = int(scale)
        if "workspace" in request.POST:
            try:
                workspace = json.loads(request.POST["workspace"])
                if not isinstance(workspace, dict) or len(request.POST["workspace"]) > 65536:
                    raise ValueError
                # Ignore obsolete fields from tabs opened before the update.
                for path in ("/messages/", "/incidents/"):
                    workspace.pop(path, None)
                for name, value in workspace.items():
                    option = name in {"remember", "mouse", "minutes"}
                    table = name.startswith(("table.messages.layout3.", "table.incidents.layout3."))
                    if not (option or table) or (value is not None and not isinstance(value, str)):
                        raise ValueError
                    if name in {"remember", "mouse"} and value not in ("0", "1"):
                        raise ValueError
                    if name == "minutes" and (not value or not value.isdecimal() or not 1 <= int(value) <= 120):
                        raise ValueError
                changes["workspace"] = workspace
            except (ValueError, TypeError):
                return JsonResponse({"detail": "Недопустимые настройки рабочего места"}, status=400)
        if not changes:
            return JsonResponse({"detail": "Нет настроек для сохранения"}, status=400)
        with transaction.atomic():
            row, _ = Setting.objects.select_for_update().get_or_create(pk=key, defaults={"value": {}})
            previous = normalized(row.value)
            if "workspace" in changes:
                changes["workspace"] = {**previous["workspace"], **changes["workspace"]}
            row.value = {**previous, **changes}
            row.save(update_fields=["value"])
            return JsonResponse(row.value)
    row = Setting.objects.filter(pk=key).first()
    return JsonResponse(normalized(row.value if row else {}))
