"""Display saved DLP results without evaluating policies or detectors."""
import math

from django import template

from policy_engine.evidence_presentation import configuration_labels, prediction_display

register = template.Library()


@register.simple_tag
def saved_analysis_issues(analysis, processing=None):
    from records.analysis_diagnostics import analysis_issues
    return analysis_issues(analysis, processing)


@register.simple_tag
def saved_detector_summary(analysis, cycle=None):
    from records.analysis_presentation import detector_summary
    return detector_summary(analysis, cycle)


@register.simple_tag
def category_detector_rows(analysis, category_id, category_groups=None, incident_evidence=False):
    from records.analysis_presentation import category_detector_summary
    if incident_evidence:
        # Do not attach a newer run to retained older findings.
        saved = (analysis or {}).get("findings", [])
        def identity(f):
            from app.evidence import ALIASES
            return (ALIASES.get(f.get("category"), f.get("category")),) + tuple(
                None if f.get(k) == "" else f.get(k) for k in (
                "rule_id", "source", "document_id", "start", "end", "configuration_sha256",
                "rule_version", "confidence", "threshold", "model_id", "model_sha256",
                "excerpt", "original_excerpt", "combination"))
        from records.analysis_presentation import evidence_identity
        evaluated = (analysis or {}).get("_evaluation_findings", [])
        def linked(match):
            signature = evidence_identity(match)
            return (any(signature == evidence_identity(f) for f in evaluated)
                    and any(signature == evidence_identity(f) for f in saved))
        if not category_groups or any(not linked(match) and (not any(identity(match) == identity(f) for f in saved)
                                      or not match.get("configuration_sha256"))
                                      for group in category_groups for match in group["matches"]):
            # Only the incident evidence itself is authoritative here. Never infer
            # negative results from another revision.
            findings = [match for group in category_groups or [] for match in group["matches"]]
            summary = category_detector_summary({"findings": findings}, category_id)
            summary["evidence_only"] = True
            return summary
    return category_detector_summary(analysis, category_id)


@register.simple_tag
def saved_trace_sections(analysis):
    from policy_engine.trial_presentation import trace_sections
    return trace_sections((analysis or {}).get("grouped_detection", {}).get("trace", []), configuration_labels(analysis)[0])


@register.simple_tag
def dlp_score_bar(score, threshold):
    if any(type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value)
           for value in (score, threshold)):
        return None
    return {"score": round(score * 100), "threshold": round(threshold * 100)}


@register.filter
def dlp_risk_band(risk):
    if risk is None:
        return "UNKNOWN"
    return "HIGH" if risk >= 70 else "MEDIUM" if risk >= 40 else "LOW"


def risk_finding_row(finding):
    labels = {"category": "Наследуется от категории", "individual": "Индивидуальный",
              "detector": "Штатный риск детектора", "stored": "Сохранённый риск: нет точного происхождения"}
    return {**finding, "risk_source_label": labels.get(finding.get("risk_source"), "Источник не сохранён")}


def hit_categories(hit, names):
    return list(dict.fromkeys(
        finding.get("historical_category") or names.get(finding.get("category"))
        or finding.get("category") or "Категория не указана"
        for finding in hit.get("findings") or []
    ))


def decision_row(decision, policy):
    if decision.get("matched") is True:
        status, label = "matched", "Находки приняты"
    elif policy.get("enabled") is False or policy.get("archived") is True:
        status, label = "disabled", "Архивирована" if policy.get("archived") else "Отключена"
    elif decision.get("matched") is False:
        status, label = "not_matched", "Инцидент не создан"
    else:
        status, label = "unknown", "Решение не сохранено"
    enabled = decision.get("risk_filter_enabled")
    minimum = decision.get("min_risk")
    if enabled is True:
        risk_filter_label = f"Фильтр по риску: минимум {minimum}" if minimum is not None else "Фильтр по риску включён"
    elif enabled is False:
        risk_filter_label = "Фильтр по риску отключён"
    else:
        risk_filter_label = ""
    return {"policy_id": decision.get("policy_id"), "name": decision.get("name") or "Политика", "status": status, "status_label": label,
            "reason": decision.get("reason"), "risk_filter_label": risk_filter_label}


@register.simple_tag
def dlp_overview(message, incidents, diagnostics, processing):
    risks = [incident.risk for incident in incidents]
    overview = {"incident_count": len(risks), "risk": max(risks, default=None),
                "current_risk": None, "category_count": None}
    if diagnostics is None:
        return overview

    analysis = (message.content.analysis or {}) if message.content_id else {}
    names, _ = configuration_labels(analysis)
    previous = processing.get("previous_evidence")
    evaluation = diagnostics.get("evaluation") if not previous else None
    active, historical = [], []
    saved_incidents = {}
    for incident in incidents:
        for hit in incident.policy_hits or []:
            if hit.get("active") is True:
                saved_incidents[str(hit.get("policy_id"))] = incident.pk
            row = {
                "policy_id": hit.get("policy_id"), "name": hit.get("name") or "Историческая политика",
                "status": "historical",
                "status_label": "Историческое совпадение",
                "risk": hit.get("risk"),
                "incident_id": incident.pk,
                "categories": hit_categories(hit, names),
                "findings": hit.get("findings") or [],
            }
            if hit.get("active") is not True or previous or diagnostics.get("pending"):
                historical.append(row)
            elif evaluation is None or diagnostics.get("legacy"):
                row.update(status="saved", status_label="Сохранённое совпадение")
                active.append(row)

    other_decisions = []
    current_risk = None
    if evaluation is not None:
        current_risk = max((hit["risk"] for hit in evaluation.hits or []
                            if hit.get("risk") is not None), default=None)
        if not diagnostics.get("legacy"):
            hits = {str(hit.get("policy_id")): hit for hit in evaluation.hits or []}
            policies = {str(policy.get("id")): policy for policy in evaluation.policy_snapshot or []}
            for decision in evaluation.decisions:
                policy_id = str(decision.get("policy_id"))
                row = decision_row(decision, policies.get(policy_id, {}))
                if row["status"] == "matched":
                    hit = hits.get(policy_id, {})
                    row.update(risk=hit.get("risk"), categories=hit_categories(hit, names),
                               findings=hit.get("findings") or [],
                               incident_id=saved_incidents.get(policy_id))
                    active.append(row)
                else:
                    other_decisions.append(row)

    overview.update(
        category_count=len({finding["category"] for finding in analysis.get("findings") or []
                            if finding.get("category")}),
        active_policies=active,
        historical_policies=historical,
        decisions=other_decisions,
        current_risk=current_risk,
        current_decisions=evaluation is not None and not diagnostics.get("legacy"),
        policy_state=diagnostics.get("policy_state", ""),
        historical_risk=bool(historical) or (bool(risks) and evaluation is not None and current_risk is None),
    )
    return overview


@register.simple_tag
def dlp_prediction_groups(analysis):
    groups = {}
    for row in prediction_display(analysis):
        groups.setdefault(row["category_title"], []).append(row)
    return groups


@register.simple_tag(takes_context=True)
def config_link(context, kind, identifier, label):
    """Navigation to existing configuration only; never resolve by title."""
    from django.urls import reverse
    from django.utils.html import format_html
    from records.models import Category, CategoryRule, Policy
    from app.category_catalog import CONTEXT_CATEGORIES, CONTEXT_MARKER, LEGACY_ALIASES
    from urllib.parse import urlencode

    request = context.get("request")
    user = getattr(request, "user", None)
    if not identifier or not user or not user.has_perm("identity.access_mice") or not user.has_perm("identity.administer"):
        return label
    identifier = str(identifier)
    cache = context.render_context.dicts[0].setdefault("mice_config_links", {})
    if not cache:
        identifiers = {identifier}
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"id", "category", "category_id", "rule_id", "policy_id"} and isinstance(item, str):
                        identifiers.add(item)
                    if isinstance(item, (dict, list, tuple)):
                        collect(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    collect(item)
        for value in context.flatten().values():
            collect(value)
        for message in (context.get("message"), getattr(context.get("incident"), "message", None)):
            if message and getattr(message, "content_id", None):
                collect(message.content.analysis)
        identifiers.update(LEGACY_ALIASES.get(key, key) for key in list(identifiers))
        cache["policy"] = set(Policy.objects.filter(pk__in=identifiers, archived=False).values_list("pk", flat=True))
        cache["category"] = set(Category.objects.filter(pk__in=identifiers).values_list("pk", flat=True))
        cache["rule"] = {rule.pk: rule for rule in CategoryRule.objects.select_related("category").filter(pk__in=identifiers)}
    url = None
    if kind == "policy":
        if identifier in cache["policy"]:
            url = reverse("policies-page") + "?" + urlencode({"edit": identifier})
    elif kind == "category":
        identifier = LEGACY_ALIASES.get(identifier, identifier)
        if identifier in cache["category"]:
            url = reverse("category-detail", kwargs={"category_id": identifier}) + "?edit=1"
    elif kind == "rule":
        rule = cache["rule"].get(identifier)
        if rule and rule.category_id not in LEGACY_ALIASES:
            system = rule.category.mode in {"builtin", "label"}
            if not system or (rule.category_id in CONTEXT_CATEGORIES and rule.config.get(CONTEXT_MARKER) is True):
                url = reverse("category-rule", kwargs={"category_id": rule.category_id, "rule_id": rule.pk})
    if not url:
        return label
    return format_html('<a class="config-link" href="{}" target="_blank" rel="noopener noreferrer" hx-boost="false" title="Открыть текущие настройки в новой вкладке">{}<svg class="config-link-icon" aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M13 5h6v6M19 5l-9 9M19 13v5a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/></svg></a>', url, label)


@register.simple_tag(takes_context=True)
def detection_reason(context, finding):
    from django.utils.html import format_html
    reason = (finding.get("combination_display") or {}).get("reason") or finding.get("reason")
    if not reason:
        return ""
    title = (finding.get("historical_rule") or {}).get("title")
    link = config_link(context, "rule", finding.get("rule_id"), title or "Правило")
    if title and title in reason:
        before, after = reason.split(title, 1)
        return format_html('{}{}{}', before, link, after)
    return format_html('{}: {}', link, reason)


@register.simple_tag
def message_policy_categories(overview, findings):
    """Associate message findings with saved policy hits, never current settings."""
    from app.evidence import ALIASES
    from records.analysis_presentation import evidence_identity

    def canonical(finding):
        key = finding.get("category")
        return ALIASES.get(key, key)

    categories = {}
    for finding in findings or []:
        categories.setdefault(canonical(finding), []).append(finding)
    result = {}
    for category, items in categories.items():
        policies = []
        seen = set()
        for row in overview.get("active_policies", []):
            if any(evidence_identity(item) == evidence_identity(hit)
                   for item in items for hit in row.get("findings", [])):
                key = row.get("policy_id") or row["name"]
                if key not in seen:
                    policies.append(row)
                    seen.add(key)
        result[category] = policies
    return result


@register.simple_tag
def saved_category_policies(mapping, category_id):
    from app.evidence import ALIASES
    return (mapping or {}).get(ALIASES.get(category_id, category_id), [])


@register.simple_tag
def analyst_policy_groups(categories, category_policies):
    """Group already-presented categories by identical saved policy sets.

    A category linked to multiple policies remains a single evidence block;
    never duplicate findings or invent a policy association.
    """
    groups = {}
    for category in categories:
        policies = saved_category_policies(category_policies, category["category"])
        key = tuple(sorted({(str(row.get("policy_id") or ""), str(row.get("name") or ""))
                            for row in policies}))
        if key not in groups:
            groups[key] = {"policies": policies, "categories": []}
        groups[key]["categories"].append(category)
    return list(groups.values())
