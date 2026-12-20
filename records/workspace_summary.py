"""Exact fallback plus optimistic, bounded refresh of UI-only summaries."""
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from records.models import Message, MessageSummary


@lru_cache(maxsize=1)
def projection_version():
    # Full HTML fragments remain release-specific.
    return (Path(settings.BASE_DIR) / "VERSION").read_text().strip()[:64]


# Bump on changes to status classification or projected fields, not UI releases.
# These two releases used identical projection logic. Drop both on the next bump.
SUMMARY_VERSION = "status-v1"
COMPATIBLE = (SUMMARY_VERSION, "2026.12.20.6", "2026.12.20.7")


def valid_summaries():
    return MessageSummary.objects.filter(valid=True, version__in=COMPATIBLE)


def apply_status_filter(rows, states):
    from records.dlp_completeness import status_message_ids
    valid = valid_summaries()
    dirty = rows.exclude(pk__in=valid.values("message_id")).order_by()
    exact_ids = status_message_ids(dirty, states)
    return rows.filter(Q(pk__in=valid.filter(state__in=states).values("message_id"))
                       | Q(pk__in=exact_ids))


def refresh_batch(*, hours=48, limit=50):
    from records.messages import populate_status, with_incident_risk
    from policy_engine.models import Evaluation
    limit = max(1, min(100, int(limit)))
    dirty = MessageSummary.objects.filter(
        Q(valid=False) | ~Q(version__in=COMPATIBLE))
    # Reserve some capacity for cold records. No full-table scan or loading
    # mail bodies. The old exact path handles the rows not yet warmed.
    hot = dirty.filter(created_at__gte=timezone.now() - timedelta(hours=hours))
    recent = list(hot.order_by("-created_at", "message_id").values_list(
        "message_id", "revision")[:max(1, limit * 4 // 5)])
    cold = list(dirty.exclude(message_id__in=[key for key, _ in recent])
                .order_by("created_at", "message_id").values_list("message_id", "revision")[:limit-len(recent)])
    expected = dict(recent + cold)
    if not expected:
        return 0
    rows = list(with_incident_risk(Message.objects.only("pk", "status", "content_id"))
                .filter(pk__in=expected))
    populate_status(rows, use_summary=False)
    latest = {}
    for value in (Evaluation.objects.filter(analysis__message_id__in=expected)
                  .order_by("analysis__message_id", "-job__created_at", "-created_at", "-pk")
                  .distinct("analysis__message_id").values(
                      "analysis__message_id", "settings_snapshot__incident_assessment__incomplete")):
        latest[value["analysis__message_id"]] = value["settings_snapshot__incident_assessment__incomplete"]
    saved = 0
    for row in rows:
        # A concurrent source transaction increments the revision atomically.
        # A stale calculation cannot clear dirty state or overwrite a newer row.
        processing = {key: row.processing[key] for key in ("state", "label", "kind", "reason")}
        saved += MessageSummary.objects.filter(message_id=row.pk, revision=expected[row.pk]).update(
            valid=True, version=SUMMARY_VERSION, state=processing["state"],
            processing=processing, attachment_count=row.attachment_count,
            incident_count=row.incident_count, assessment_incomplete=latest.get(row.pk),
            updated_at=timezone.now())
    return saved


def summary_stats():
    from django.db.models import Count, Q
    values = MessageSummary.objects.aggregate(
        total=Count("pk"),
        ready=Count("pk", filter=Q(valid=True, version__in=COMPATIBLE)))
    values["dirty"] = values["total"] - values["ready"]
    return values
