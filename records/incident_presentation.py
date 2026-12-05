"""Read-only incident presentation; never evaluate or mutate stored evidence."""
import json


def incident_overview(incident):
    active, historical = [], []
    covered = set()
    for hit in incident.policy_hits or []:
        findings = hit.get("findings") or []
        covered.update(evidence_key(finding) for finding in findings)
        row = dict(hit)
        row["findings"] = findings
        row["risk_findings"] = [risk_display(finding) for finding in findings
                                if "risk_source" in finding or "category_risk" in finding]
        (active if hit.get("active") is True else historical).append(row)
    for rows in (active, historical):
        rows.sort(key=lambda hit: hit.get("risk") if isinstance(hit.get("risk"), int) else -1, reverse=True)
    unique = {evidence_key(finding): finding for finding in incident.findings or []}
    for hit in active + historical:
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


def risk_display(finding):
    labels = {"category": "Наследуется от категории", "individual": "Индивидуальный",
              "detector": "Штатный риск детектора", "stored": "Сохранённый риск: нет точного происхождения"}
    return {**finding, "risk_source_label": labels.get(finding.get("risk_source"), "Источник не сохранён")}
