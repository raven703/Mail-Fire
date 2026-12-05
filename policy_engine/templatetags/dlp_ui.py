"""Display-only helpers. Do not evaluate policies or detectors here."""
import math
from django import template
from policy_engine.evidence_presentation import configuration_labels

register = template.Library()


@register.simple_tag
def dlp_score_bar(score, threshold):
    if any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1
           for x in (score, threshold)):
        return None
    return {"score": round(score * 100), "threshold": round(threshold * 100)}


@register.simple_tag
def dlp_overview(message, incidents, processing=None):
    analysis = (message.content.analysis or {}) if message.content_id else {}
    names, _ = configuration_labels(analysis)
    findings = analysis.get("findings") or []
    active, historical = [], []
    risks = []
    for incident in incidents:
        risks.append(incident.risk)
        for hit in incident.policy_hits or []:
            categories = dict.fromkeys(
                f.get("historical_category") or f.get("category") or "Категория не указана"
                for f in hit.get("findings", [])
            )
            row = {
                "name": hit.get("name") or "Историческая политика",
                "active": hit.get("active") is True,
                "risk": hit.get("risk"),
                "incident_id": incident.pk,
                "categories": [names.get(c, c) for c in categories],
            }
            (active if row["active"] else historical).append(row)
    risk = max(risks, default=None)
    return {
        "category_count": len({f.get("category") for f in findings if f.get("category")}),
        "active_policies": active, "historical_policies": historical,
        "incident_count": len(risks), "risk": risk,
        "risk_band": ("HIGH" if risk >= 70 else "MEDIUM" if risk >= 40 else "LOW") if risk is not None else "UNKNOWN",
    }
