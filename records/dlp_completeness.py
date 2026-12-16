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
ACTIVE = ("PENDING", "RUNNING")
FAILED = ("DEAD", "CANCELLED")
LIMITED_LABEL = "Проверено с ограничениями"
STAGE_NAMES = {
    "analysis.grouped": "Групповые детекторы", "neural.grouped": "Групповые детекторы / ML",
    "llm.grouped": "LLM-арбитраж", "semantic.detect": "Семантическая проверка",
    "visual.detect": "Визуальная проверка",
    "ml.infer": "ML", "neural.infer": "Нейросетевые детекторы",
}


def _content_meta(ids):
    return {r["pk"]: r for r in Content.objects.filter(pk__in=ids).values(
        "pk", "analysis__analysis_generation", "analysis__configuration_sha256",
        "analysis__grouped_detection_pending", "analysis__grouped_detection__pending_llm",
        "analysis__grouped_detection__needs_review",
        "analysis__grouped_detection__review_only", "analysis__engine_errors",
        "analysis__core_analysis_status", "analysis__grouped_detection__ocr_quality",
        "analysis__grouped_detection__scope_limits",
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
        kind__in=DETECTOR_KINDS, status__in=ACTIVE, payload__message_id=message.pk,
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
        running = any(j["status"] == "RUNNING" for j in active)
        names = ", ".join(dict.fromkeys(STAGE_NAMES[j["kind"]] for j in active))
        return result("PROCESSING" if running else "PENDING",
                      "Проверки выполняются" if running else "Ожидает проверок",
                      "Не завершены: " + names)
    if any(j["status"] in FAILED for j in stages):
        names = ", ".join(dict.fromkeys(STAGE_NAMES[j["kind"]] for j in stages if j["status"] in FAILED))
        return result("PARTIAL", "Неполный анализ", "Ошибка или отмена проверки: " + names)
    if group_pending:
        return result("PARTIAL", "Неполный анализ", "Нет подтверждения завершения групповых детекторов")
    if policy_state in ("waiting", "running"):
        return result("PROCESSING" if policy_state == "running" else "PENDING",
                      "Оценка политик" if policy_state == "running" else "Ожидает оценки политик",
                      "Решение политик ещё не сохранено")
    if policy_state == "error":
        return result("PARTIAL", "Ошибка оценки политик", "Оценка политик завершилась ошибкой или отменена")
    if core_status == "PARTIAL" or current.get("analysis__grouped_detection__needs_review") is True:
        quality = current.get("analysis__grouped_detection__ocr_quality")
        scope = current.get("analysis__grouped_detection__scope_limits")
        errors = current.get("analysis__engine_errors")
        valid_ocr = (isinstance(quality, dict)
                     and all(type(quality.get(k)) is int and quality[k] > 0 for k in ("documents", "accepted", "skipped")))
        valid_scope = (isinstance(scope, list) and bool(scope)
                       and all(code in ("document_limit", "window_limit") for code in scope))
        if (core_status == "PARTIAL" and current.get("analysis__core_analysis_status") == "ANALYZED"
                and policy_state == "saved" and evaluation.get("incomplete") is True
                and errors == [{"engine": "grouped", "error": "incomplete_detection"}]
                and (valid_ocr or valid_scope) and (quality is None or valid_ocr) and (scope is None or valid_scope)):
            reasons = []
            if valid_ocr:
                accepted, skipped = quality["accepted"], quality["skipped"]
                reasons.append(f"OCR: принято {accepted} из {accepted + skipped} блоков; "
                               f"исключено из-за низкой уверенности: {skipped}. Вложений: {quality['documents']}.")
            if valid_scope:
                from app.check_diagnostics import reason_label
                reasons.extend(reason_label(code) + "." for code in dict.fromkeys(scope))
            return result("PARTIAL", LIMITED_LABEL, " ".join(reasons))
        if (current.get("analysis__grouped_detection__review_only") is True
                and all(e.get("engine") == "grouped" and e.get("error") == "incomplete_detection"
                        for e in current.get("analysis__engine_errors") or [])):
            # Presentation only: keep PARTIAL for filters, risk retention and policy semantics.
            return result("PARTIAL", "Требуется проверка", "Проверки выполнены; требуется решение аналитика")
        return result("PARTIAL", "Неполный анализ", "Часть проверок не завершена или требует проверки")
    if policy_state == "saved" and evaluation.get("incomplete") is False:
        return result("ANALYZED", "Обработано", "")
    if policy_state == "saved" and evaluation.get("incomplete") is True:
        return result("PARTIAL", "Неполный анализ", "Сохранённая оценка отмечена как неполная")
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
    jobs = list(WorkItem.objects.filter(kind__in=DETECTOR_KINDS + ("policy.evaluate",))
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
