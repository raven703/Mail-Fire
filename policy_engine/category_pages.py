"""Native category/rule editing, sharing the original rule validators."""

import json
from urllib.parse import urlencode
from uuid import uuid4

from django import forms
from django.db import transaction
from django.db.models import Q
from django.forms import modelformset_factory
from django.forms.models import BaseModelFormSet
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from app.category_catalog import CONTEXT_CATEGORIES, CONTEXT_MARKER, LEGACY_ALIASES, possible_duplicates
from policy_engine.rule_forms import BuiltinContextRuleForm
from policy_engine.rule_forms import StructuredRuleForm as RuleForm
from records.models import Audit, Category, CategoryRule
from app.rule_groups import OFFICE_CATEGORY, threat_rule_error
from policy_engine.group_pages import group_editor_context, group_rows, initial_groups, parse_groups, validate_group_submission


class CategoryForm(forms.ModelForm):
    base_risk = forms.IntegerField(required=False, min_value=0, max_value=100, initial=70)
    inherit_all = forms.BooleanField(required=False, label='Использовать базовый риск для всех правил')
    confirm_distinct = forms.BooleanField(required=False, label="Это другая категория, несмотря на похожее название")
    leader = forms.ChoiceField(required=False, label='Ведущее правило')
    supporter = forms.ChoiceField(required=False, label='Подтверждающее правило')
    upper = forms.FloatField(required=False, min_value=0, max_value=1, label='Верхний порог самостоятельного обнаружения')
    lower = forms.FloatField(required=False, min_value=0, max_value=1, label='Нижний порог ведущего')
    support_threshold = forms.FloatField(required=False, min_value=0, max_value=1, label='Порог подтверждения')

    def clean_name(self):
        value = self.cleaned_data["name"]
        if self.instance.pk and Category.objects.filter(pk=self.instance.pk, name=value).exists():
            return value
        rows = list(Category.objects.filter(active=True).exclude(mode="label").values_list("pk", "name"))
        if any(name.casefold() == value.casefold() and pk != self.instance.pk for pk, name in rows):
            raise forms.ValidationError("Категория с таким названием уже существует.")
        duplicates = possible_duplicates(value, rows, self.instance.pk)
        if duplicates and not self.fields["confirm_distinct"].to_python(self.data.get(self.add_prefix("confirm_distinct"))):
            raise forms.ValidationError("Возможный дубль: " + ", ".join(name for _, name in duplicates[:5])
                + ". Используйте существующую категорию или подтвердите, что нужна другая.")
        return value

    def __init__(self, *args, **kwargs):
        self.grouping = kwargs.pop("grouping", False)
        if kwargs.get("instance") is None:
            kwargs["instance"] = Category(mode="custom", group_name="Конфиденциальные данные")
        super().__init__(*args, **kwargs)
        from pipeline.inference import enabled
        self.fields['mode'].widget.choices = [
            ('custom', 'Правила'),
            ('ml', 'ML' if enabled('ml') else 'ML (выключен в конфигурации развёртывания)')]
        # During POST the same formset can enable a previously disabled rule.
        # Only existing rules from this category may be selected; effective
        # enabled/deleted state is validated against the submitted formset.
        rows = CategoryRule.objects.filter(category_id=self.instance.pk)
        if not self.is_bound or self.data.get(self.add_prefix("mode")) not in {"custom", "rules"}:
            rows = rows.filter(enabled=True)
        rows = list(rows.values_list('pk', 'title')) if self.instance.pk else []
        for key in ('leader', 'supporter'):
            self.fields[key].choices = [('', '— Выберите правило —')] + rows
        for key, value in (self.instance.combination or {}).items():
            if key in self.fields:
                self.initial[key] = value
        if self.grouping:
            self.fields["match_mode"].required = False
            for key in ("leader", "supporter", "upper", "lower", "support_threshold"):
                self.fields[key].disabled = True
                self.initial.pop(key, None)
        self.fields["description"].required = False
        if self.instance.mode == "rules":
            self.initial["mode"] = "custom"

    class Meta:
        model = Category
        fields = ["name", "group_name", "description", "mode", "match_mode", "active", "base_risk"]
        widgets = {
            "mode": forms.Select(choices=[("custom", "Правила"), ("ml", "ML (выключен)")]),
            "match_mode": forms.Select(choices=[("any", "Любое правило — OR"), ("all", "Все включённые правила — AND"), ('priority', 'Приоритетное обнаружение')]),
        }

    def clean_mode(self):
        value = self.cleaned_data["mode"]
        if self.instance.pk and self.instance.mode == "builtin":
            return "builtin"
        if value == "rules":
            value = "custom"
        if value not in {"custom", "ml"}:
            raise forms.ValidationError("Неизвестный режим категории")
        return value

    def clean_match_mode(self):
        if self.grouping:
            return "any"
        value = self.cleaned_data["match_mode"]
        if value not in {"any", "all", 'priority'}:
            raise forms.ValidationError("Неизвестная логика")
        return value

    def clean(self):
        values = super().clean()
        if values.get('base_risk') is None:
            values['base_risk'] = self.instance.base_risk
        if not self.grouping and values.get('match_mode') == 'priority' and not self.instance.combination.get("groups"):
            for key in ('leader', 'supporter', 'upper', 'lower', 'support_threshold'):
                if key not in self.errors and values.get(key) in (None, ''):
                    self.add_error(key, "Обязательное поле для приоритетного обнаружения.")
            if self.errors:
                return values
            if values['leader'] == values['supporter']:
                self.add_error('supporter', "Выберите другое подтверждающее правило.")
                return values
            if values['lower'] > values['upper']:
                self.add_error('lower', "Нижний порог не должен превышать верхний.")
                return values
            from app.detector_combination import validate
            try:
                self.instance.combination = validate({k: values.get(k) for k in
                    ('leader', 'supporter', 'upper', 'lower', 'support_threshold')},
                    [v for v, _ in self.fields['leader'].choices if v])
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return values


class CategoryRuleSet(BaseModelFormSet):
    require_enabled = True

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        live = [form for form in self.forms if form.cleaned_data and not form.cleaned_data.get("DELETE")]
        if self.require_enabled and not any(form.cleaned_data.get("enabled") for form in live):
            raise forms.ValidationError("Активной категории нужно хотя бы одно включённое правило. Включите правило или отключите категорию на вкладке «Основное».")


class BuiltinRiskForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ['base_risk', 'override_builtin_risk']
        labels = {'override_builtin_risk': 'Использовать базовый риск категории вместо штатного риска детектора'}


CategoryRules = modelformset_factory(
    CategoryRule, form=RuleForm, formset=CategoryRuleSet, extra=0, can_delete=True, min_num=0,
    max_num=100, validate_max=True, absolute_max=105,
)


def category_rules(data, category=None, *, prefix="rules"):
    rows = CategoryRule.objects.filter(category=category) if category and category.pk else CategoryRule.objects.none()
    return CategoryRules(data, queryset=rows.order_by("priority", "pk"), prefix=prefix)


def priority_rules_valid(form, rules):
    if form.instance.pk == OFFICE_CATEGORY:
        if rules is not None:
            rows = [{"id": f.instance.pk, "kind": f.cleaned_data.get("kind"), "enabled": f.cleaned_data.get("enabled")}
                    for f in rules.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        else:
            rows = [{"id": r.pk, "kind": r.kind, "enabled": r.enabled}
                    for r in CategoryRule.objects.filter(category=form.instance)]
        error = threat_rule_error(form.instance.combination, rows)
        if error:
            form.add_error(None, error)
            return False
    if form.instance.combination.get("groups") or form.cleaned_data.get("match_mode") != "priority" or rules is None:
        return True
    selected = {f.instance.pk for f in rules.forms
                if f.cleaned_data.get("enabled") and not f.cleaned_data.get("DELETE")}
    required = {form.cleaned_data["leader"], form.cleaned_data["supporter"]}
    if not required <= selected:
        form.add_error(None, "Ведущее и подтверждающее правила должны остаться включёнными.")
        return False
    return True


@transaction.atomic
def save_category(actor, form, rules, groups=None):
    row = form.save(commit=False)
    previous_groups = None
    if row.pk:
        current = Category.objects.select_for_update().get(pk=row.pk)
        if current.combination.get("groups") or current.pk == OFFICE_CATEGORY:
            row.combination = current.combination
            row.match_mode = current.match_mode
            if groups is not None:
                rows = group_rows(current)
                try:
                    previous_groups = validate_group_submission(current, initial_groups(current, rows), rows)
                except (ValueError, KeyError, TypeError):
                    pass  # An explicit valid edit can repair an older invalid group.
        if current.mode in {"builtin", "label"}:
            raise ValueError("Системные категории нельзя изменять")
    else:
        row.pk = "CUSTOM_" + uuid4().hex
    row.save()
    if rules is not None:
        instances = rules.save(commit=False)
        for deleted in rules.deleted_objects:
            deleted.deleted_at = timezone.now()
            deleted.save(update_fields=["deleted_at"])
            Audit.objects.create(actor=actor.pk, action="rule_delete", target=deleted.pk,
                                 details={"category_id": row.pk, "title": deleted.title})
        for rule in instances:
            rule.category = row
            rule.created_at = timezone.now()
            rule.save()
    if form.cleaned_data.get('inherit_all'):
        count = CategoryRule.objects.filter(category=row).exclude(config__contains={'builtin_context': True}).update(inherit_risk=True)
        Audit.objects.create(actor=actor.pk, action='category_inherit_all', target=row.pk, details={'rules': count})
    if groups is not None:
        # Validate against the rows actually saved, under the category lock.
        groups = validate_group_submission(row, groups, group_rows(row))
        if groups != previous_groups:
            row.combination = {"groups": groups}
            row.match_mode = "any"
            row.save(update_fields=["combination", "match_mode"])
            Audit.objects.create(actor=actor.pk, action="category_groups_update", target=row.pk)
    Audit.objects.create(actor=actor.pk, action="category_update", target=row.pk)
    return row


def draft_group_rows(category, rules):
    """Use stable form prefixes for new rows until their real IDs are saved."""
    if rules is None:
        return group_rows(category), {}
    rows, aliases = [], {}
    for item in rules.forms:
        values = item.cleaned_data
        if not values or values.get("DELETE") or (item.instance._state.adding and not item.has_changed()):
            continue
        key = "draft:" + item.prefix if item.instance._state.adding else item.instance.pk
        aliases[key] = item.instance.pk
        rows.append({"id": key, "title": values.get("title") or values["kind"],
                     "kind": values["kind"], "enabled": values.get("enabled", False)})
    return rows, aliases


def remap_group_ids(groups, aliases):
    for group in groups:
        group["rules"] = [aliases.get(key, key) for key in group["rules"]]
        for role in ("leader", "supporter"):
            if role in group:
                group[role] = aliases.get(group[role], group[role])
    return groups


@require_http_methods(["GET", "POST"])
def categories(request, category_id=None, rule_id=None):
    if not request.user.is_authenticated:
        return redirect("login-page")
    admin = request.user.has_perm("identity.administer")
    if not request.user.has_perm("identity.access_mice") or (request.method == "POST" and not admin):
        return HttpResponseForbidden("Недостаточно прав")
    kind = request.GET.get("kind", "all")
    if kind not in {"all", "system", "custom"}:
        kind = "all"
    query = request.GET.get("q", "").strip()[:200]
    list_filters = {key: value for key, value in (("kind", kind), ("q", query))
                    if value and (key != "kind" or value != "all")}

    def filtered_url(route, **kwargs):
        url = reverse(route, kwargs=kwargs or None)
        return url + ("?" + urlencode(list_filters) if list_filters else "")

    category_list_url = filtered_url("categories-page")
    category = get_object_or_404(Category, pk=category_id) if category_id else None
    rule = get_object_or_404(CategoryRule, pk=rule_id, category=category) if rule_id else None
    system = category and category.mode in {"builtin", "label"}
    context_allowed = bool(category and category.mode == "builtin" and category.pk in CONTEXT_CATEGORIES)
    if category and category.pk in LEGACY_ALIASES and request.method == "GET":
        return redirect(filtered_url("category-detail", category_id=LEGACY_ALIASES[category.pk]))
    data = request.POST if request.method == "POST" else None
    action = data.get("action", "save") if data is not None else ""
    editing_rule = bool(rule or request.GET.get("rule") == "new" or (data and data.get("entity") == "rule"))
    editing = admin and (editing_rule or action == "save" or request.GET.get("new") == "1" or request.GET.get("edit") == "1")
    form = rules_form = None
    groups_context = {}
    groups_required = bool(category and (category.pk == OFFICE_CATEGORY or category.combination.get("groups")))
    groups_enabled = bool(groups_required or (data is not None and data.get("use_rule_groups") == "on"))
    group_error = ""
    builtin_risk_edit = bool(category and category.mode == 'builtin' and not editing_rule and editing)
    if request.method == "POST" and system and not builtin_risk_edit and not (context_allowed and editing_rule and action in {"save", "delete_context"}):
        return HttpResponseForbidden("Встроенный детектор и метки обучения нельзя менять здесь")
    if action == "delete_context" and context_allowed:
        if request.method != "POST" or not admin or rule is None:
            return HttpResponseForbidden("Недостаточно прав")
        with transaction.atomic():
            Category.objects.select_for_update().get(pk=category.pk)
            rule = get_object_or_404(CategoryRule.objects.select_for_update(), pk=rule.pk, category=category,
                                     config__builtin_context=True)
            rule.deleted_at = timezone.now()
            rule.save(update_fields=["deleted_at"])
            Audit.objects.create(actor=request.user.pk, action="rule_delete", target=rule.pk,
                                 details={"category_id": category.pk, "title": rule.title})
        return redirect(filtered_url("category-detail", category_id=category.pk))
    if context_allowed and rule and rule.config.get(CONTEXT_MARKER) is not True:
        return HttpResponseForbidden("Историческое правило не является правилом контекста")
    if action == "archive" and category:
        with transaction.atomic():
            category = Category.objects.select_for_update().get(pk=category.pk)
            category.active = False
            category.save(update_fields=["active"])
            Audit.objects.create(actor=request.user.pk, action="category_archive", target=category.pk)
        return redirect(category_list_url)
    if builtin_risk_edit:
        form = BuiltinRiskForm(data, instance=category)
        if data is not None and form.is_valid():
            with transaction.atomic():
                current = Category.objects.select_for_update().get(pk=category.pk, mode='builtin')
                before = {'base_risk': current.base_risk, 'override_builtin_risk': current.override_builtin_risk}
                current.base_risk = form.cleaned_data['base_risk']
                current.override_builtin_risk = form.cleaned_data['override_builtin_risk']
                current.save(update_fields=['base_risk', 'override_builtin_risk'])
                Audit.objects.create(actor=request.user.pk, action='category_risk_update', target=current.pk,
                                     details={'before': before, 'after': form.cleaned_data})
            return redirect(filtered_url('category-detail', category_id=category.pk))
    elif editing and (not system or (context_allowed and editing_rule)):
        if editing_rule:
            if not category:
                return HttpResponseForbidden("Правила недоступны для этой категории")
            form = (BuiltinContextRuleForm if context_allowed else RuleForm)(data, instance=rule or CategoryRule(category=category))
            if data is not None and form.is_valid():
                with transaction.atomic():
                    current = Category.objects.select_for_update().get(pk=category.pk)
                    if context_allowed:
                        if current.mode != 'builtin' or current.pk not in CONTEXT_CATEGORIES:
                            return HttpResponseForbidden('Категория изменилась')
                        if not rule and CategoryRule.objects.filter(category=current, config__builtin_context=True).count() >= 30:
                            return HttpResponse('Не более 30 правил контекста', status=400)
                    elif current.mode in {"builtin", "label"}:
                        return HttpResponseForbidden("Категория изменилась")
                    item = form.save(commit=False)
                    threat_error = ""
                    if current.pk == OFFICE_CATEGORY:
                        rows = [{"id": r.pk, "kind": r.kind, "enabled": r.enabled}
                                for r in CategoryRule.objects.filter(category=current).exclude(pk=item.pk)]
                        rows.append({"id": item.pk, "kind": item.kind, "enabled": item.enabled})
                        threat_error = threat_rule_error(current.combination, rows)
                    if threat_error:
                        form.add_error(None, threat_error)
                    elif (current.match_mode == "priority" and
                            item.pk in {current.combination.get("leader"), current.combination.get("supporter")}
                            and not item.enabled):
                        form.add_error("enabled", "Сначала измените ведущее или подтверждающее правило в настройках категории.")
                    else:
                        item.category = current
                        item.created_at = timezone.now()
                        item.save()
                        Audit.objects.create(actor=request.user.pk, action="rule_update", target=item.pk)
                if not form.errors:
                    return redirect(filtered_url("category-detail", category_id=category.pk))
        else:
            supports_groups = bool(category and category.mode in {"custom", "rules", "ml"})
            use_groups = supports_groups and groups_enabled and data is not None
            form = CategoryForm(data, instance=category, grouping=use_groups)
            rules_form = category_rules(data, category)
            submitted = None
            draft_rows = None
            if data is not None:
                form_valid = form.is_valid()
                needs_rules = data.get("mode") in {"custom", "rules"}
                submitted_rules = rules_form if needs_rules or "rules-TOTAL_FORMS" in data else None
                rules_form.require_enabled = needs_rules and (form.cleaned_data.get("active", True) if form_valid else True)
                rules_valid = submitted_rules is None or submitted_rules.is_valid()
                if use_groups:
                    try:
                        candidate = parse_groups(data.get("groups"))
                        submitted = candidate
                        if rules_valid:
                            draft_rows, aliases = draft_group_rows(category, submitted_rules)
                            checked = validate_group_submission(category, candidate, draft_rows)
                            if form_valid:
                                save_category(request.user, form, submitted_rules,
                                              remap_group_ids(checked, aliases))
                                return redirect(category_list_url)
                    except (ValueError, KeyError, TypeError) as exc:
                        group_error = str(exc)
                elif form_valid and rules_valid and priority_rules_valid(form, submitted_rules):
                    save_category(request.user, form, submitted_rules)
                    return redirect(category_list_url)
            if supports_groups:
                groups_context = group_editor_context(request, category, submitted, draft_rows)
                groups_context.update(groups_required=groups_required, groups_enabled=groups_enabled,
                                      group_error=group_error, group_tab=True)
    rows = Category.objects.order_by("group_name", "name")
    rows = rows.exclude(pk__in=LEGACY_ALIASES).exclude(mode="label")
    if kind == "system":
        rows = rows.filter(mode="builtin")
    elif kind == "custom":
        rows = rows.exclude(mode="builtin")
    if category and category.mode == "label":
        return redirect("/models/?tab=label")
    if query:
        rows = rows.filter(Q(name__icontains=query) | Q(group_name__icontains=query) | Q(pk__icontains=query))
    response = render(request, "policy_engine/categories.html", {
        "category_list_url": category_list_url,
        "categories": rows, "category": category, "system": system, "admin": admin, "kind": kind, "query": query,
        "rules": (CategoryRule.objects.filter(category=category, config__builtin_context=True) if context_allowed else
                  CategoryRule.objects.filter(category=category)).order_by("priority", "created_at") if category else [],
        "form": form, "rules_form": rules_form, "editing_rule": editing_rule,
        "context_allowed": context_allowed,
        **groups_context,
        "category_initial_tab": "groups" if group_error or request.GET.get("tab") == "groups" else "main",
        'risk_category': category,
        'builtin_risk_edit': builtin_risk_edit,
        'risk_editor_data': risk_editor_data(category, form, rules_form, editing_rule),
    }, status=400 if data is not None else 200)
    if data is not None:
        response["X-MICE-Form-Errors"] = "true"
    return response


def risk_editor_data(category, form=None, rules=None, editing_rule=False):
    """Server-validated advisory plus data for live draft diagnostics."""
    from policy_engine.risk import risk_snapshot, configuration_warnings
    from records.models import Policy
    snapshot = risk_snapshot()
    cid = category.pk if category else '__new__'
    if form is not None and form.is_bound and form.is_valid():
        if editing_rule:
            row = snapshot['rules'].get(form.instance.pk)
            if row:
                row.update(risk=form.cleaned_data['risk'], inherit_risk=form.cleaned_data['inherit_risk'], active=form.cleaned_data['enabled'])
        elif cid in snapshot['categories']:
            snapshot['categories'][cid]['base_risk'] = form.cleaned_data['base_risk']
            if 'override_builtin_risk' in form.cleaned_data:
                snapshot['categories'][cid]['override_builtin_risk'] = form.cleaned_data['override_builtin_risk']
            if form.cleaned_data.get('inherit_all'):
                for row in snapshot['rules'].values():
                    if row['category_id'] == cid and not row['context']:
                        row['inherit_risk'] = True
    if rules is not None and rules.is_bound and rules.is_valid():
        for item in rules:
            if item.cleaned_data:
                snapshot['rules'][item.instance.pk or item.prefix] = {
                    'category_id': cid, 'risk': item.cleaned_data.get('risk', 70),
                    'inherit_risk': item.cleaned_data.get('inherit_risk', False), 'context': False,
                    'active': item.cleaned_data.get('enabled', False) and not item.cleaned_data.get('DELETE')}
    policies = [{'name': p.name, 'conditions': p.conditions} for p in Policy.objects.filter(enabled=True, archived=False)]
    warnings = [{'policy': p['name'], **w} for p in policies for w in configuration_warnings(p['conditions'], snapshot)
                if w['category_id'] == cid]
    return {'snapshot': snapshot, 'policies': policies, 'category_id': cid, 'warnings': warnings}


@require_http_methods(["GET", "POST"])
def category_picker_add(request):
    if not request.user.is_authenticated or not request.user.has_perm("identity.administer"):
        return HttpResponseForbidden("Недостаточно прав")
    if request.headers.get("HX-Request") != "true":
        return redirect("/categories/?new=1")
    data = request.POST if request.method == "POST" else None
    form = CategoryForm(data)
    rules = category_rules(data)
    if data is not None and form.is_valid():
        needs_rules = form.cleaned_data["mode"] in {"custom", "rules"}
        if not form.cleaned_data["active"]:
            form.add_error("active", "Для выбора в разметке категория должна быть активной")
        elif (not needs_rules or rules.is_valid()) and priority_rules_valid(form, rules if needs_rules else None):
            row = save_category(request.user, form, rules if needs_rules else None)
            response = HttpResponse(status=204)
            response["HX-Trigger"] = json.dumps({"mice:category-created": {"id": row.pk, "name": row.name,
                                                                         "group": row.group_name}})
            return response
    return render(request, "policy_engine/_picker_create_dialog.html", {"form": form, "rules_form": rules},
                  status=400 if data is not None else 200)
