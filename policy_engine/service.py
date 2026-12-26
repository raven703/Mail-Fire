"""Policy-only evaluation of persisted evidence; no parser/OCR/inference imports."""

import hashlib
import json

from pipeline.smtp_config import internal_domains
from django.db import transaction
from django.utils import timezone

from pipeline.services import enqueue, finish, locked_current
from policy_engine.catalog import DETECTORS
from policy_engine.models import AnalysisRevision, Evaluation, PolicyRevision
from policy_engine.rules import classify_direction
from records.models import Category, CategoryRule, Incident, MailEvent, Message, Outbox, Policy, Setting


class EvidenceUnavailable(ValueError):
    pass



def reevaluate_batch(job):
    identifiers = job.payload["message_ids"]
    progress = {"completed": 0, "queued": 0, "skipped": 0, **job.output}
    for message_id in identifiers[progress["completed"]:]:
        with transaction.atomic():
            current = locked_current(job.pk, job.token)
            try:
                request_evaluation(message_id, f"batch:{job.pk}")
            except (EvidenceUnavailable, Message.DoesNotExist):
                progress["skipped"] += 1
            else:
                progress["queued"] += 1
            progress["completed"] += 1
            current.output = progress
            current.save(update_fields=["output"])
    finish(job.pk, job.token, progress)

def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


@transaction.atomic
def request_evaluation(message_id, request_id):
    message = Message.objects.select_for_update(of=("self",)).select_related("content").get(pk=message_id)
    if not message.content_id or message.status not in {"ANALYZED", "PARTIAL"}:
        raise EvidenceUnavailable("Saved analysis is not available for policy-only evaluation")
    content = message.content
    if not isinstance(content.analysis, dict) or not isinstance(content.analysis.get("findings"), list):
        raise EvidenceUnavailable("Saved findings are missing")
    results = {
        "analysis": content.analysis,
        "content_id": content.pk,
        "sender": message.sender,
        "recipients": message.recipients,
        "detector_version": content.version,
        "status": message.status,
    }
    analysis, _ = AnalysisRevision.objects.get_or_create(
        message=message,
        fingerprint=digest(results),
        defaults={"detector_version": content.version, "message_status": message.status, "results": results},
    )
    snapshots, revision_ids = [], []
    for policy in Policy.objects.order_by("priority", "id"):
        snapshot = {
            "id": policy.pk,
            "name": policy.name,
            "version": policy.version,
            "enabled": policy.enabled,
            "archived": policy.archived,
            "shadow": policy.shadow,
            "priority": policy.priority,
            "conditions": policy.conditions,
        }
        revision, _ = PolicyRevision.objects.get_or_create(
            policy_id=policy.pk,
            version=policy.version,
            fingerprint=digest(snapshot),
            defaults={"snapshot": snapshot},
        )
        snapshots.append(snapshot)
        revision_ids.append(str(revision.pk))
    detector_config = Setting.objects.filter(pk="detectors").first()
    config = {
        "detectors": detector_config.value if detector_config else {},
        "active_categories": sorted(Category.objects.filter(active=True).values_list("id", flat=True)),
        "internal_domains": internal_domains(),
        "event_ids": sorted(MailEvent.objects.filter(message=message).values_list("id", flat=True)),
        "active_rule_ids": list(CategoryRule.objects.filter(
            enabled=True, category__active=True).values_list("pk", flat=True)),
    }
    from policy_engine.risk import risk_snapshot
    config['risk'] = risk_snapshot()
    config['risk']['detectors'] = config['detectors']
    config['risk_sha256'] = digest(config['risk'])
    if not config["event_ids"]:
        raise EvidenceUnavailable("No delivery events available")
    job = enqueue(
        "policy.evaluate",
        {
            "message_id": message.pk,
            "analysis_id": str(analysis.pk),
            "policies": snapshots,
            "policy_revision_ids": revision_ids,
            "settings": config,
        },
        f"policy:{message.pk}:{request_id}",
    )
    return job


def enqueue_notifications(incident):
    from pipeline.incident_email import incident_notice

    incident_notice(incident)
    row = Setting.objects.filter(pk="integrations").first()
    if row is None:
        return
    # Incident/message lock in caller serializes creation for all destinations.
    for destination in row.value.get("destinations", []):
        if not destination.get("enabled", True):
            continue
        target = destination["url"]
        notice, _ = Outbox.objects.get_or_create(
            incident=incident,
            destination=target,
            defaults={
                "payload": {
                    "class_uid": 2001,
                    "category_uid": 2,
                    "activity_id": 1,
                    "time": timezone.now().isoformat(),
                    "event_id": incident.event_id,
                    "incident_id": incident.pk,
                    "risk": incident.risk,
                    "categories": sorted({finding["category"] for finding in incident.findings}),
                    "url": "/incidents/" + incident.pk,
                }
            },
        )
        enqueue(
            "notifications.deliver", {"outbox_id": notice.pk}, f"notification:{notice.pk}", max_attempts=8
        )


@transaction.atomic
def evaluate(job):
    locked_current(job.pk, job.token)
    payload = job.payload
    analysis = AnalysisRevision.objects.get(pk=payload["analysis_id"], message_id=payload["message_id"])
    message = Message.objects.select_for_update().get(pk=payload["message_id"])
    # Serialized message lock prevents an older queued snapshot from replacing
    # newer incident decisions after out-of-order worker completion.
    if Evaluation.objects.filter(analysis__message=message, job__created_at__gt=job.created_at).exists():
        finish(job.pk, job.token, {"evaluation_complete": False, "superseded": True})
        return
    config = payload["settings"]
    evidence = analysis.results
    saved_analysis = evidence["analysis"]
    current_content = evidence.get("content_id") == message.content_id
    if not current_content or message.status not in {"ANALYZED", "PARTIAL"}:
        finish(job.pk, job.token, {"evaluation_complete": False, "superseded": True})
        return
    if saved_analysis.get("grouped_detection_pending") and "grouped_detection" not in saved_analysis:
        finish(job.pk, job.token, {"evaluation_complete": False, "awaiting_grouped_detection": True})
        return
    from app.evidence import ALIASES
    direction = classify_direction(evidence["sender"], evidence["recipients"], config["internal_domains"])
    events = list(MailEvent.objects.filter(message=message, pk__in=config["event_ids"]).order_by("id"))
    if not events:
        raise EvidenceUnavailable("Delivery context was removed")
    MailEvent.objects.filter(pk__in=[event.pk for event in events]).update(direction=direction)
    disabled = {
        category
        for key, value in DETECTORS.items()
        if not config["detectors"].get(key, True)
        for category in value[2]
    }
    from app.risk import apply_risks
    from policy_engine.risk import policy_decision
    source_findings = apply_risks(evidence['analysis']['findings'], config['risk']) if 'risk' in config else evidence['analysis']['findings']
    findings = [
        finding
        for original in source_findings
        for finding in [{**original, "category": ALIASES.get(original["category"], original["category"])}]
        if finding["category"] in config["active_categories"]
        and finding["category"] not in disabled
        and (finding.get("source") not in {"custom-keywords", "custom-regex", "custom-reference", "custom-ml", 'custom-horizon', 'custom-llm'}
             or "active_rule_ids" not in config or finding.get("rule_id") in config["active_rule_ids"]
             or ('risk' in config and (finding.get('supporting_rules') or finding.get('risk_source') == 'stored')))
        and not (
            not config["detectors"].get("ml", True)
            and finding.get("source") in {"supervised-ml", "custom-ml"}
        )
        and not (finding.get('source') == 'custom-horizon' and not config['detectors'].get('horizon', False))
    ]
    reanalysis_required = False
    saved_config = evidence['analysis'].get('configuration_snapshot', {})
    if 'risk' in config and saved_config:
        builtin_directions = {key: row['mail_directions'] for key, row in config['risk']['categories'].items()
                              if row['active'] and row['mode'] == 'builtin' and not row['unified_rules']
                              and row.get('mail_directions')}
        reanalysis_required = (saved_config.get('builtin_mail_directions', {}) != builtin_directions)
        for group in saved_config.get('groups', []):
            old_category = group['category']
            current_category = config['risk']['categories'].get(old_category['id'])
            if current_category and (
                    any(old_category.get(k) != current_category.get(k) for k in ('mode', 'match_mode', 'combination') if k in old_category)
                    or old_category.get('mail_directions', []) != current_category.get('mail_directions', [])):
                reanalysis_required = True
            old_ids = {r['id'] for r in group['rules']}
            current_ids = {rid for rid, r in config['risk']['rules'].items()
                           if r['category_id'] == old_category['id'] and r['active']}
            if old_ids != current_ids:
                reanalysis_required = True
            for old_rule in group['rules']:
                current = config['risk']['rules'].get(old_rule['id'])
                if current and any(old_rule.get(k) != current.get(k) for k in ('kind', 'config')):
                    reanalysis_required = True
    config = {**config, 'reanalysis_required': reanalysis_required}
    matched, decisions = [], []
    for policy in payload["policies"]:
        conditions = policy["conditions"]
        matches, decision = policy_decision(policy, findings, direction, evidence['sender'])
        decisions.append(decision)
        if not matches:
            continue
        matched.append(
            {
                "policy_id": policy["id"],
                "name": policy["name"],
                "version": policy["version"],
                "conditions": conditions,
                "risk": max(f["risk"] for f in matches),
                "findings": matches,
                "active": True,
                "event_ids": [event.pk for event in events],
            }
        )
    incident = Incident.objects.select_for_update().filter(message=message).first()
    previous = Evaluation.objects.filter(analysis__message=message).order_by(
        "-job__created_at", "-created_at").first()
    trace = saved_analysis.get("grouped_detection", {}).get("trace", [])
    from records.dlp_completeness import pending_current_checks
    pending = pending_current_checks(message)
    from app.check_diagnostics import execution_diagnostics
    execution = execution_diagnostics(saved_analysis)
    config = {**config, "execution_diagnostics": execution}
    incomplete = (analysis.message_status != "ANALYZED" or pending or
                  any(execution[key] for key in ("errors", "scope", "review", "unknown")) or
                  any(step.get("coverage") == "incomplete" for step in trace) or
                  bool(saved_analysis.get("grouped_detection", {}).get("needs_review")) or
                  bool(saved_analysis.get("grouped_detection", {}).get("pending_llm")))
    retained_findings = []
    if incident:
        previous_assessment = previous.settings_snapshot.get("incident_assessment", {}) if previous else {}
        prior_findings = list(incident.findings or []) + previous_assessment.get("retained_findings", [])
        # A previous threat in an attachment cannot be cleared solely by
        # sampling different windows of that attachment.
        for step in trace:
            if step.get("coverage") != "targeted":
                continue
            for finding in prior_findings:
                if finding.get("category") != step.get("category"):
                    continue
                if finding.get("document_id") != step.get("document_id") and finding.get("filename") != step.get("document"):
                    continue
                start, end = finding.get("start"), finding.get("end")
                if not (finding.get("document_id") == step.get("document_id")
                        and isinstance(start, int) and isinstance(end, int) and 0 <= start < end and any(
                        isinstance(w.get("start"), int) and isinstance(w.get("end"), int)
                        and w["start"] <= start <= end <= w["end"]
                        and w.get("rules") and all(r.get("score") is not None for r in w["rules"])
                        for w in step.get("windows", []))):
                    incomplete = True
        if incomplete:
            retained_findings = [f for i, f in enumerate(prior_findings) if f not in prior_findings[:i]]
    calculated_risk = max((hit["risk"] for hit in matched), default=0)
    previous_risk = incident.risk if incident else None
    # Incomplete evidence must not lower a previously registered risk.
    from app.check_diagnostics import retained_risk
    risk = retained_risk(calculated_risk, previous_risk, incomplete)
    assessment = {
        "risk": risk, "calculated_risk": calculated_risk, "previous_risk": previous_risk,
        "incomplete": incomplete, "retained": incomplete and risk > calculated_risk,
        "retained_findings": retained_findings,
        "operation": ("reevaluation" if previous and previous.analysis_id == analysis.pk else
                      "reanalysis" if previous or incident else "initial"),
    }
    if matched or incident:
        prior = {str(hit.get("policy_id")): dict(hit) for hit in incident.policy_hits} if incident else {}
        # Preserve evidence not represented by legacy policy hits before replacing
        # the materialized current findings. Full policy revisions remain in Evaluation.
        if incident:
            orphaned = [f for f in incident.findings if not any(
                f in hit.get("findings", []) for hit in prior.values())]
            if orphaned:
                assessment["legacy_findings"] = orphaned
            if not previous:
                assessment["legacy_policy_hits"] = list(prior.values())
        for hit in prior.values():
            hit["active"] = False
        prior.update({hit["policy_id"]: hit for hit in matched})
        history, current_findings = list(prior.values()), []
        for hit in matched:
            for finding in hit.get("findings", []):
                if finding not in current_findings:
                    current_findings.append(finding)
        if incident:
            incident.policy_hits, incident.findings, incident.risk = history, current_findings, risk
            incident.save(update_fields=["policy_hits", "findings", "risk"])
        else:
            primary_id = matched[0]["policy_id"]
            incident = Incident.objects.create(
                message=message, event=events[0],
                policy_id=primary_id if Policy.objects.filter(pk=primary_id).exists() else None,
                policy_hits=history, findings=current_findings, risk=risk,
            )
            enqueue_notifications(incident)
    config["incident_assessment"] = assessment
    from records.dlp_completeness import classify_cycle
    config["dlp_status"] = classify_cycle(analysis.message_status, {
        "analysis__execution_diagnostics": execution,
        "restricted_mail": bool(saved_analysis.get("mail_exclusion")),
        "analysis__grouped_detection_pending": saved_analysis.get("grouped_detection_pending"),
        "analysis__grouped_detection__pending_llm": saved_analysis.get("grouped_detection", {}).get("pending_llm"),
    }, [], {"pk": job.pk, "status": "DONE"}, {
        "job_id": job.pk, "decisions_present": True, "incomplete": incomplete,
    })["state"] if not pending else "PROCESSING"
    Evaluation.objects.create(
        job=job,
        analysis=analysis,
        policy_revisions=payload["policy_revision_ids"],
        policy_snapshot=payload["policies"],
        settings_snapshot=config,
        hits=matched,
        decisions=decisions,
        risk_findings=findings,
    )
    # Never changes message completeness: PARTIAL remains PARTIAL.
    finish(
        job.pk,
        job.token,
        {
            "evaluation_complete": True,
            "matches": len(matched),
            "analysis_id": str(analysis.pk),
            "analysis_status": analysis.message_status,
        },
    )
