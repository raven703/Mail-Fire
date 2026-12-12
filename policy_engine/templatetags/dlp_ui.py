"""Display saved DLP results without evaluating policies or detectors."""
import math

from django import template

from policy_engine.evidence_presentation import configuration_labels, prediction_display

register = template.Library()


@register.simple_tag
def saved_detector_summary(analysis):
    from records.analysis_presentation import detector_summary
    return detector_summary(analysis)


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
        if not category_groups or any(not any(identity(match) == identity(f) for f in saved)
                                      or not match.get("configuration_sha256")
                                      for group in category_groups for match in group["matches"]):
            return category_detector_summary(None, category_id)
    return category_detector_summary(analysis, category_id)


@register.simple_tag
def saved_trace_sections(analysis):
    from policy_engine.trial_presentation import trace_sections
    return trace_sections((analysis or {}).get("grouped_detection", {}).get("trace", []))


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
    return {"name": decision.get("name") or "Политика", "status": status, "status_label": label,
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
                "name": hit.get("name") or "Историческая политика",
                "status": "historical",
                "status_label": "Историческое совпадение",
                "risk": hit.get("risk"),
                "incident_id": incident.pk,
                "categories": hit_categories(hit, names),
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
        historical_risk=bool(historical) or (bool(risks) and evaluation is not None and current_risk is None),
    )
    return overview


@register.simple_tag
def dlp_prediction_groups(analysis):
    groups = {}
    for row in prediction_display(analysis):
        groups.setdefault(row["category_title"], []).append(row)
    return groups
