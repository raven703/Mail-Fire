"""Read-only incident presentation; never evaluate or mutate stored evidence."""
import json

from policy_engine.templatetags.dlp_ui import risk_finding_row


def incident_overview(incident):
    active, historical = [], []
    covered = set()
    for hit in incident.policy_hits or []:
        findings = hit.get("findings") or []
        covered.update(evidence_key(finding) for finding in findings)
        row = dict(hit)
        row["findings"] = findings
        row["risk_findings"] = [risk_finding_row(finding) for finding in findings
                                if "risk_source" in finding or "category_risk" in finding]
        (active if hit.get("active") is True else historical).append(row)
    for rows in (active, historical):
        rows.sort(key=lambda hit: hit.get("risk") if isinstance(hit.get("risk"), int) else -1, reverse=True)
    # Older rows can still contain the union of active and historical evidence.
    historical_keys = {evidence_key(f) for hit in historical for f in hit["findings"]}
    active_keys = {evidence_key(f) for hit in active for f in hit["findings"]}
    unique = {evidence_key(f): f for f in incident.findings or []
              if evidence_key(f) not in historical_keys or evidence_key(f) in active_keys}
    for hit in active:
        for finding in hit["findings"]:
            unique.setdefault(evidence_key(finding), finding)
    categories = {finding.get("category") for finding in unique.values() if finding.get("category")}
    unmatched = [finding for key, finding in unique.items() if key not in covered]
    highest = max((hit["risk"] for hit in active if isinstance(hit.get("risk"), int)), default=None)
    return {
        "active": active, "historical": historical,
        "category_count": len(categories), "finding_count": len(unique),
        "unmatched": unmatched, "active_risk": highest,
        "highest_hits": [hit for hit in active if highest is not None and hit.get("risk") == highest],
    }


def evidence_key(finding):
    return json.dumps(finding, ensure_ascii=False, sort_keys=True)


def assessment_history(entries):
    """Effective stored risk, not merely the maximum of the newest policy hits."""
    rows = []
    for entry in entries:
        assessment = entry.settings_snapshot.get("incident_assessment", {})
        calculated = max((hit["risk"] for hit in entry.hits), default=0)
        rows.append({
            "date": entry.created_at,
            "risk": assessment.get("risk", calculated),
            "calculated_risk": assessment.get("calculated_risk", calculated),
            "previous_risk": assessment.get("previous_risk"),
            "incomplete": assessment.get("incomplete", False),
            "retained": assessment.get("retained", False),
            "operation": assessment.get("operation", ""),
            "reanalysis_required": entry.settings_snapshot.get("reanalysis_required", False),
            "legacy_findings": assessment.get("legacy_findings", []),
            "policy_hits": entry.hits,
            "legacy_policy_hits": assessment.get("legacy_policy_hits", []),
            "reasons": [{"policy": hit["name"], "risk": hit["risk"],
                         "reason": hit["findings"][0].get("reason") if hit.get("findings") else ""}
                        for hit in entry.hits],
        })
    for index, row in enumerate(rows[:-1]):
        if row["previous_risk"] is None:
            row["previous_risk"] = rows[index + 1]["risk"]
    return rows
