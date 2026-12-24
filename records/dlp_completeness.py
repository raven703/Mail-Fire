"""Read-only end-to-end status, separate from Message.status used by workers.

Batch scalar metadata for the visible messages. Do not fetch message text, job
payloads, model artifacts or saved evidence. Never infer a negative from absence.
"""
from collections import defaultdict

from django.db.models import BooleanField, Case, F, Q, Value, When
from django.db.models.fields.json import KeyTextTransform

from pipeline.models import WorkItem
from policy_engine.models import AnalysisRevision, Evaluation
from records.models import Content

GROUP_KINDS = ("analysis.grouped", "neural.grouped", "llm.grouped")
OPTIONAL_KINDS = ("visual.detect", "semantic.detect", "ml.infer", "neural.infer")
DETECTOR_KINDS = GROUP_KINDS + OPTIONAL_KINDS
PROCESSING_KINDS = ("ocr.complete", "ocr.deep", "detection.detect")
ACTIVE = ("PENDING", "RUNNING")
FAILED = ("DEAD", "CANCELLED")
LIMITED_LABEL = "Частичный анализ"
STAGE_NAMES = {
    "analysis.grouped": "Групповые детекторы", "neural.grouped": "Групповые детекторы / ML",
    "llm.grouped": "LLM-арбитраж", "semantic.detect": "Семантическая проверка",
    "visual.detect": "Визуальная проверка",
    "ml.infer": "ML", "neural.infer": "Нейросетевые детекторы",
    "ocr.complete": "OCR", "ocr.deep": "OCR", "detection.detect": "Проверка распознанного текста",
}


def _content_meta(ids):
    return {r["pk"]: r for r in Content.objects.filter(pk__in=ids).annotate(
        restricted_mail=Case(When(analysis__has_key="mail_exclusion", then=Value(True)),
                             default=Value(False), output_field=BooleanField()),
    ).values(
        "pk", "analysis__analysis_generation", "analysis__configuration_sha256",
        "analysis__grouped_detection_pending", "analysis__grouped_detection__pending_llm",
        "analysis__grouped_detection__needs_review",
        "analysis__grouped_detection__review_only", "analysis__engine_errors",
        "analysis__core_analysis_status", "analysis__grouped_detection__ocr_quality",
        "analysis__grouped_detection__scope_limits",
        "analysis__execution_diagnostics", "restricted_mail",
    )}


def _same_run(current, source):
    if not current or not source:
        return False
    if current["pk"] == source["pk"]:
        return True
    generation = current["analysis__analysis_generation"]
    return bool(generation and generation == source["analysis__analysis_generation"]
                and current["analysis__configuration_sha256"] == source["analysis__configuration_sha256"])


def pending_current_checks(message):
    """Ignore trials, superseded work and unfinished previous generations."""
    jobs = list(WorkItem.objects.filter(
        kind__in=DETECTOR_KINDS + PROCESSING_KINDS, status__in=ACTIVE, payload__message_id=message.pk,
    ).exclude(payload__has_key="trial").filter(
        Q(output__superseded__isnull=True) | Q(output__superseded=False)
    ).annotate(source_key=KeyTextTransform("content_id", "payload")).values("source_key"))
    meta = _content_meta({message.content_id} | {j["source_key"] for j in jobs if j["source_key"]})
    return any(_same_run(meta.get(message.content_id), meta.get(j["source_key"])) for j in jobs)


def _work_state(jobs):
    if any(j["status"] == "RUNNING" for j in jobs):
        return "running"
    if any(j["status"] == "PENDING" for j in jobs):
        return "waiting"
    if any(j["status"] in FAILED for j in jobs):
        return "error"
    return "unknown"


def classify_cycle(core_status, current, stages, policy, evaluation):
    """Pure state machine; active current-generation work wins over old results."""
    current = current or {}
    group = [j for j in stages if j["kind"] in GROUP_KINDS]
    grouped_state = _work_state(group)
    group_pending = (current.get("analysis__grouped_detection_pending") is True
                     or current.get("analysis__grouped_detection__pending_llm") is True)
    if grouped_state == "unknown" and not group_pending:
        grouped_state = "saved" if group and all(j["status"] == "DONE" for j in group) else "unknown"
    if policy and policy["status"] in ACTIVE:
        policy_state = "running" if policy["status"] == "RUNNING" else "waiting"
    elif policy and policy["status"] in FAILED:
        policy_state = "error"
    elif evaluation and (not policy or evaluation["job_id"] == policy["pk"]):
        policy_state = "saved" if evaluation["decisions_present"] else "legacy"
    else:
        policy_state = "unknown"

    def result(state, label, reason):
        return {"state": state, "label": label, "reason": reason, "group_state": grouped_state,
                "policy_state": policy_state, "group_pending": group_pending}

    active = [j for j in stages if j["status"] in ACTIVE]
    if active:
        running = policy_state == "running" or any(j["status"] == "RUNNING" for j in active)
        names = ", ".join(dict.fromkeys(STAGE_NAMES[j["kind"]] for j in active))
        return result("PROCESSING" if running else "PENDING",
                      "Выполняется анализ" if running else "Ожидает анализа",
                      "Не завершены: " + names)
    if policy_state in ("waiting", "running"):
        return result("PROCESSING" if policy_state == "running" else "PENDING",
                      "Выполняется анализ" if policy_state == "running" else "Ожидает анализа",
                      "Решение политик ещё не сохранено")
    from app.check_diagnostics import execution_diagnostics, reason_label
    diagnostics = current.get("analysis__execution_diagnostics")
    if not isinstance(diagnostics, dict) or any(not isinstance(diagnostics.get(key), list)
                                               for key in ("errors", "scope", "review", "quality", "unknown")):
        # Legacy metadata can prove a failure, never complete execution.
        diagnostics = execution_diagnostics({"engine_errors": current.get("analysis__engine_errors") or []})
        diagnostics["unknown"].append("no_saved_result")

    def completed(state, label, codes):
        value = result(state, label, "; ".join(reason_label(code) for code in codes))
        value["diagnostics"] = diagnostics
        return value

    if policy_state == "error" or any(j["status"] in FAILED for j in stages) or diagnostics.get("errors"):
        return completed("FAILED", "Ошибка анализа", diagnostics.get("errors") or ["terminal_failure"])
    if diagnostics.get("scope"):
        return completed("PARTIAL", LIMITED_LABEL, diagnostics["scope"])
    if diagnostics.get("review"):
        return completed("REVIEW", "Требуется проверка", diagnostics["review"])
    if (not group_pending and not diagnostics.get("unknown") and policy_state == "saved"
            and evaluation.get("incomplete") is False):
        if current.get("restricted_mail"):
            return result("EXCLUDED", "Исключено",
                          "По правилу исключения; полный анализ не выполнялся.")
        return completed("ANALYZED", "Обработано", [])
    return result("UNKNOWN", "Полнота не подтверждена", "Нет актуальной подтверждённой оценки политик")


def cycle_states(messages):
    """Bounded batch queries for a page/detail, exact generation and content.

    Only the latest job per detector kind is authoritative for terminal failure;
    active current-run work is never hidden by a more recent sibling.
    Policy jobs are linked by the saved revision's exact content, not by subject.
    """
    messages = [m for m in messages if m.status in ("ANALYZED", "PARTIAL")]
    if not messages:
        return {}
    ids = [m.pk for m in messages]
    jobs = list(WorkItem.objects.filter(kind__in=DETECTOR_KINDS + PROCESSING_KINDS + ("policy.evaluate",))
                .exclude(payload__has_key="trial")
                .annotate(mail_key=KeyTextTransform("message_id", "payload"),
                          source_key=KeyTextTransform("content_id", "payload"),
                          revision_key=KeyTextTransform("analysis_id", "payload"))
                .filter(mail_key__in=ids)
                .filter(Q(output__superseded__isnull=True) | Q(output__superseded=False))
                .values("pk", "kind", "status", "mail_key", "source_key", "revision_key", "created_at")
                .order_by("-created_at", "-pk"))
    content_ids = {m.content_id for m in messages if m.content_id} | {j["source_key"] for j in jobs if j["source_key"]}
    meta = _content_meta(content_ids)
    revisions = {str(r["pk"]): r for r in AnalysisRevision.objects.filter(message_id__in=ids)
                 .annotate(content_key=KeyTextTransform("content_id", "results"))
                 .filter(content_key=F("message__content_id"))
                 .values("pk", "message_id", "content_key")}
    # Evaluation only for this exact content and completed work.
    evaluations = {}
    for r in (Evaluation.objects.filter(analysis_id__in=[r["pk"] for r in revisions.values()], job__status="DONE")
              .annotate(decisions_present=Case(
                  When(~Q(decisions=[]), then=Value(True)),
                  When(policy_snapshot=[], job__output__evaluation_complete=True, then=Value(True)),
                  default=Value(False), output_field=BooleanField()))
              .values("job_id", "analysis__message_id", "settings_snapshot__incident_assessment__incomplete",
                      "decisions_present")
              .order_by("-job__created_at", "-job_id")):
        evaluations.setdefault(r["analysis__message_id"], {
            "job_id": r["job_id"],
            "incomplete": r["settings_snapshot__incident_assessment__incomplete"],
            "decisions_present": r["decisions_present"],
        })
    by_id = {m.pk: m for m in messages}
    stage_jobs = defaultdict(list)
    policies = {}
    seen = set()
    for j in jobs:
        m = by_id.get(j["mail_key"])
        if m is None:
            continue
        if j["kind"] == "policy.evaluate":
            revision = revisions.get(j["revision_key"])
            if revision and revision["message_id"] == m.pk:
                previous = policies.get(m.pk)
                if previous is None or (j["status"] in ACTIVE and previous["status"] not in ACTIVE):
                    policies[m.pk] = j
        elif _same_run(meta.get(m.content_id), meta.get(j["source_key"])):
            key = (m.pk, j["kind"])
            if key not in seen or j["status"] in ACTIVE:
                stage_jobs[m.pk].append(j)
            seen.add(key)
    return {m.pk: classify_cycle(m.status, meta.get(m.content_id), stage_jobs[m.pk],
                                 policies.get(m.pk), evaluations.get(m.pk)) for m in messages}


def classified_messages(rows):
    """Yield each message's presentation status in a single bounded pass.

    Process bounded batches without loading message bodies or current settings.
    """
    from records.processing_status import describe, latest_jobs
    batch = []
    def collect():
        cycles = cycle_states(batch)
        jobs = latest_jobs([m for m in batch if m.status == "PENDING"])
        return [(m, describe(m, jobs.get(m.pk), cycles.get(m.pk))["state"]) for m in batch]

    for message in rows.only("pk", "status", "content_id").iterator(chunk_size=500):
        if getattr(message, "summary_state", None):
            yield message, message.summary_state
            continue
        batch.append(message)
        if len(batch) == 500:
            yield from collect()
            batch.clear()
    if batch:
        yield from collect()


def message_statuses(rows):
    for message, state in classified_messages(rows):
        yield message.pk, state


def status_message_ids(rows, states):
    return [pk for pk, state in message_statuses(rows) if state in states]


def cohort_statuses(rows):
    """Classify a cohort once, sharing results between all counters."""
    from django.db.models import OuterRef, Subquery
    from records.workspace_options import options
    from records.workspace_summary import valid_summaries

    if options()["projection"]:
        states = valid_summaries().filter(message_id=OuterRef("pk")).values("state")
        rows = rows.annotate(summary_state=Subquery(states[:1]))
    return classified_messages(rows)


def status_message_groups(rows):
    groups = defaultdict(list)
    for message, state in cohort_statuses(rows):
        groups[state].append(message.pk)
    return groups
