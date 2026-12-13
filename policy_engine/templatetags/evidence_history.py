"""Resolve presentation only from saved analysis snapshots, never live config."""
import json

from django import template

from app.evidence import ALIASES
from policy_engine.models import AnalysisRevision, Evaluation
from policy_engine.templatetags.dlp_ui import dlp_risk_band, risk_finding_row
from policy_engine.evidence_presentation import (
    combination_display, configuration_labels, exact_excerpt_parts,
    highlighted_body, reader_body_parts, method_label, prediction_display, score_text,
)
from records.models import Attachment, CategoryRule, Content, Incident, Message, Setting

register = template.Library()


@register.simple_tag(takes_context=True)
def historical_findings(context, findings):
    message = context.get("message")
    incident = context.get("incident")
    if incident is not None:
        message = getattr(incident, "message", message)
    snapshots = []
    if message is not None:
        # Revisions remain available even when the message is reanalysed.
        snapshots = [row.results.get("analysis", {}) for row in
                     AnalysisRevision.objects.filter(message=message).order_by("created_at")]
        if message.content_id:
            snapshots.append(message.content.analysis or {})
    deleted = set()
    if message is not None:
        deleted = set(CategoryRule.all_objects.filter(deleted_at__isnull=False,
                      pk__in=[row.get("rule_id") for row in findings or []]).values_list("pk", flat=True))
    result = []
    for finding in findings or []:
        row = dict(finding)
        for key in ("category", "rule_id", "source", "rule_version"):
            row.setdefault(key, "")
        row["rule_deleted"] = row.get("rule_id") in deleted
        for analysis in snapshots:
            if row.get("historical_rule"):
                break
            if row.get("configuration_sha256") and row["configuration_sha256"] != analysis.get("configuration_sha256"):
                continue
            if finding not in analysis.get("findings", []):
                continue
            for group in analysis.get("configuration_snapshot", {}).get("groups", []):
                for rule in group.get("rules", []):
                    if rule["id"] == row.get("rule_id"):
                        row["historical_rule"] = rule
                        row["historical_category"] = group["category"].get("name", group["category"]["id"])
            if row.get("historical_rule"):
                break
        if message is not None and not row.get("historical_rule"):
            archive = Setting.objects.filter(pk="dlp_ru2_history").first()
            if archive:
                rule = archive.value.get("rules", {}).get(row.get("rule_id"))
                if rule:
                    row["historical_rule"] = rule
                    row["historical_category"] = archive.value.get("categories", {}).get(row.get("category"), row.get("category"))
        # Resolve all score labels from the same saved configuration, never
        # the current editable rules. Prefer an exact historical finding.
        saved = next((analysis for analysis in snapshots
                      if (not row.get("configuration_sha256") or
                          row["configuration_sha256"] == analysis.get("configuration_sha256"))
                      and finding in analysis.get("findings", [])), None)
        if saved is None and row.get("configuration_sha256"):
            saved = next((analysis for analysis in snapshots
                          if row["configuration_sha256"] == analysis.get("configuration_sha256")), None)
        _, labels = configuration_labels(saved)
        row["combination_display"] = combination_display(row, labels)
        row["excerpt_parts"] = exact_excerpt_parts(row)
        row["excerpt_has_exact"] = any(part["marked"] for part in row["excerpt_parts"])
        row["display_confidence"] = f"{row['confidence']:.4f}".replace('.', ',') if type(row.get('confidence')) in (int, float) else '—'
        row["display_threshold"] = f"{row['threshold']:.4f}".replace('.', ',') if type(row.get('threshold')) in (int, float) else '—'
        row["method_title"] = method_label(row.get("ml_engine") or row.get("source"))
        result.append(row)
    return result


def current_policy_evaluation(message):
    if not message.content_id:
        return None
    evaluation = (Evaluation.objects.filter(analysis__message=message, analysis__results__content_id=message.content_id,
                                            job__status="DONE")
                  .select_related("analysis", "job").order_by("-job__created_at", "-created_at").first())
    if evaluation is None or evaluation.analysis.results.get("content_id") != message.content_id:
        return None
    from pipeline.models import WorkItem
    revisions = AnalysisRevision.objects.filter(message=message, results__content_id=message.content_id)
    from django.db.models import CharField
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Cast
    if WorkItem.objects.filter(kind="policy.evaluate", payload__message_id=message.pk,
                               created_at__gt=evaluation.job.created_at).annotate(
        revision_key=KeyTextTransform("analysis_id", "payload")
    ).filter(revision_key__in=revisions.annotate(key=Cast("pk", CharField())).values("key"),
             status__in=["PENDING", "RUNNING", "DEAD", "CANCELLED"]).exists():
        return None
    return evaluation


@register.simple_tag(takes_context=True)
def risk_diagnostics(context):
    message = context.get("message")
    request = context.get("request")
    if message is None or request is None or not request.user.has_perm("identity.view_originals"):
        return None
    cycle = (context.get("processing") or {}).get("cycle") or {}
    state = cycle.get("policy_state")
    evaluation = current_policy_evaluation(message)
    if evaluation is None:
        return {"pending": state in ("waiting", "running") or not state,
                "policy_state": state or "unknown"}
    if state in ("waiting", "running", "error", "unknown"):
        return {"pending": state in ("waiting", "running"), "policy_state": state}
    incident = Incident.objects.filter(message=message).first()
    rows = historical_findings(context, evaluation.risk_findings)
    return {"evaluation": evaluation, "findings": [risk_finding_row(row) for row in rows],
            "incident": incident, "legacy": not evaluation.decisions and not (
                evaluation.policy_snapshot == [] and evaluation.job.output.get("evaluation_complete") is True),
            "policy_state": state or "saved", "pending": False}


def group_findings(findings, document_names=None):
    """Group only for display. Preserve every finding and historical rule revision."""
    document_names = document_names or {}
    groups = {}
    for finding in findings:
        row = dict(finding)
        rule = row.get("historical_rule") or {}
        # Do not present parameters from two revisions as one historical rule.
        key = (row.get("category"), row.get("rule_id"), row.get("source"),
               row.get("historical_category"), row.get("rule_version"), row.get("version"),
               json.dumps(rule, sort_keys=True, ensure_ascii=False))
        if key not in groups:
            groups[key] = {"finding": row, "risk": row.get("risk") or 0, "matches": []}
        group = groups[key]
        group["risk"] = max(group["risk"], row.get("risk") or 0)
        document_id = row.get("document_id")
        if document_id == "body":
            row["document_label"] = "Тело письма"
        elif document_id in document_names:
            row["document_label"] = "Вложение: " + document_names[document_id]
        elif row.get("filename"):
            row["document_label"] = "Файл: " + row["filename"]
        elif not document_id or document_id == "message":
            row["document_label"] = "Письмо (источник не уточнён)"
        else:
            row["document_label"] = "Документ: " + str(document_id)
        group["matches"].append(row)
    return list(groups.values())


def group_categories(groups):
    """Optional category-level presentation; retain all original method groups."""
    result = {}
    for group in groups:
        cid = group['finding'].get('category')
        bucket = result.setdefault(cid, {'category':cid, 'name':group['finding'].get('historical_category') or cid,
                                        'methods':[], 'groups':[]})
        for row in [group['finding']] + group['finding'].get('supporting_rules', []):
            method = row.get('ml_engine') or row.get('source', '')
            if method not in bucket['methods']:
                bucket['methods'].append(method)
        bucket['groups'].append(group)
    return list(result.values())


@register.simple_tag(takes_context=True)
def category_findings(context, findings, risk_findings=None):
    groups = group_categories(grouped_findings(context, findings))
    risks = {}
    for finding in risk_findings or []:
        rows = risks.setdefault(finding.get("category"), {})
        key = (finding.get("category_risk"), finding.get("risk"),
               finding["risk_source_label"], finding.get("original_risk"))
        rows[key] = {"category_risk": key[0], "applied": key[1],
                     "source": key[2], "original": key[3], "band": dlp_risk_band(key[1])}
    for group in groups:
        group["method_labels"] = list(dict.fromkeys(method_label(method) for method in group["methods"]))
        group["risk_rows"] = list(risks.get(ALIASES.get(group["category"], group["category"]), {}).values())
    return groups


@register.simple_tag(takes_context=True)
def grouped_findings(context, findings):
    incident = context.get("incident")
    if not findings and incident is not None:
        # Older incidents may have only policy-hit evidence. Collapse exact
        # duplicates across policies, without changing the stored findings.
        findings = []
        seen = set()
        for hit in getattr(incident, "policy_hits", []) or []:
            for row in hit.get("findings", []):
                key = json.dumps(row, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    findings.append(row)
    rows = historical_findings(context, findings)
    message = getattr(incident, "message", None) if incident is not None else context.get("message")
    attachment = context.get("attachment")
    if message is None and isinstance(attachment, Attachment):
        message = attachment.message
    names = {}
    if isinstance(message, Message):
        document_ids = {row.get("document_id") for row in rows} - {None, "", "body", "message"}
        if document_ids:
            names.update(Attachment.objects.filter(message=message, pk__in=document_ids).values_list("pk", "name"))
            missing = document_ids - names.keys()
            if missing:
                # PR #18 preserves old attachment identities in previous Content.
                ids = [value for value in AnalysisRevision.objects.filter(message=message).values_list(
                    "results__content_id", flat=True
                ) if isinstance(value, str)]
                for snapshot in Content.objects.filter(pk__in=ids).values_list("analysis__attachment_snapshot", flat=True):
                    for item in snapshot or []:
                        if isinstance(item, dict) and item.get("id") in missing and isinstance(item.get("name"), str):
                            names[item["id"]] = item["name"]
    return group_findings(rows, names)


@register.simple_tag
def message_highlights(text, analysis):
    return highlighted_body(text, analysis)


@register.simple_tag
def message_reader_parts(text, analysis, attachments):
    return reader_body_parts(text, analysis, bool(attachments))


@register.simple_tag
def ml_prediction_rows(analysis):
    return prediction_display(analysis)
