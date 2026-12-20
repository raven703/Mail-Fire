"""Read-only analytics and live monitoring. Never enqueue analysis or change data."""
import csv
import json
from datetime import timedelta, timezone as utc_zone
from django.db import connection
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import TruncDay, TruncHour, TruncMinute, TruncWeek, TruncMonth, ExtractIsoWeekDay, ExtractHour
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from records.models import Audit, Category, Incident, MailEvent, Message
from records.ui_filters import period_bounds, resolve_period
from records.workspace import HIGH_RISK, MEDIUM_RISK, OPEN_STATUSES, STATUS_LABELS

DIRECTIONS = ("INBOUND", "OUTBOUND", "INTERNAL", "UNKNOWN")
TABS = ("summary", "live", "violations", "investigations", "reports")
UTC = utc_zone.utc


def utc_stamp(value):
    """Legacy timestamps store UTC without tzinfo; JSON must be unambiguous."""
    if timezone.is_naive(value):
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()

def cohort(start, end):
    return Message.objects.filter(created_at__gte=start, created_at__lt=end).annotate(
        direction=Subquery(MailEvent.objects.filter(message_id=OuterRef("pk")).order_by("created_at", "pk").values("direction")[:1]),
        risk=Subquery(Incident.objects.filter(message_id=OuterRef("pk")).order_by("-risk", "pk").values("risk")[:1]),
    )

def direction_rows(messages):
    counts = dict(messages.values("direction").annotate(n=Count("pk")).values_list("direction", "n"))
    return [{"key": k, "count": counts.get(k, 0) if k != "UNKNOWN" else
             sum(v for d, v in counts.items() if d not in DIRECTIONS[:3])} for k in DIRECTIONS]

def flow_counts(messages):
    from records.dlp_completeness import cohort_statuses
    counts = dict(total=0, no_incident=0, high=0, medium=0, low=0, with_incident=0,
                  analyzed=0, pending=0, incomplete=0)
    # Stream the annotated risk with each status. No ID sets or second archive scan.
    for message, state in cohort_statuses(messages):
        risk = message.risk
        counts["total"] += 1
        counts["with_incident"] += risk is not None
        if state == "ANALYZED":
            counts["analyzed"] += 1
            band = ("no_incident" if risk is None else "high" if risk >= HIGH_RISK
                    else "medium" if risk >= MEDIUM_RISK else "low")
            counts[band] += 1
        elif state in ("PENDING", "PROCESSING", "RETRYING"):
            counts["pending"] += 1
        elif state in ("PARTIAL", "FAILED", "UNKNOWN", "REVIEW"):
            counts["incomplete"] += 1
    return counts

def band_counts(rows):
    return rows.aggregate(high=Count("pk", filter=Q(risk__gte=HIGH_RISK)),
                          medium=Count("pk", filter=Q(risk__gte=MEDIUM_RISK, risk__lt=HIGH_RISK)),
                          low=Count("pk", filter=Q(risk__lt=MEDIUM_RISK)))

def time_series(rows, bucket, incident=False):
    base = rows.annotate(t=bucket("created_at", tzinfo=UTC)).values("t")
    if incident:
        base = base.annotate(high=Count("pk", filter=Q(risk__gte=HIGH_RISK)),
                             medium=Count("pk", filter=Q(risk__gte=MEDIUM_RISK, risk__lt=HIGH_RISK)),
                             low=Count("pk", filter=Q(risk__lt=MEDIUM_RISK)))
    else:
        base = base.annotate(count=Count("pk"))
    return [{**row, "t": utc_stamp(row["t"])} for row in base.order_by("t")]

def saved_breakdown(start, end):
    # Current saved policy matches, distinct incident IDs. Historical hits excluded.
    # No raw message text is returned.
    with connection.cursor() as cursor:
        cursor.execute("""SELECT hit->>'name', count(DISTINCT i.id)
            FROM incidents i CROSS JOIN LATERAL jsonb_array_elements(
              CASE jsonb_typeof(i.policy_hits) WHEN 'array' THEN i.policy_hits ELSE '[]'::jsonb END
            ) hit WHERE i.created_at >= %s AND i.created_at < %s
              AND hit->>'active' = 'true' AND hit->>'name' IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC, 1""", [start, end])
        policies = [{"name": n, "count": c} for n, c in cursor.fetchall()]
        cursor.execute("""WITH category_hits AS (
            SELECT i.id, i.message_id, f->>'category' AS category
            FROM incidents i CROSS JOIN LATERAL jsonb_array_elements(
              CASE jsonb_typeof(i.policy_hits) WHEN 'array' THEN i.policy_hits ELSE '[]'::jsonb END
            ) hit CROSS JOIN LATERAL jsonb_array_elements(
              CASE jsonb_typeof(hit->'findings') WHEN 'array' THEN hit->'findings' ELSE '[]'::jsonb END
            ) f WHERE i.created_at >= %s AND i.created_at < %s AND hit->>'active' = 'true'
            UNION ALL
            SELECT i.id, i.message_id, f->>'category'
            FROM incidents i CROSS JOIN LATERAL jsonb_array_elements(
              CASE jsonb_typeof(i.findings) WHEN 'array' THEN i.findings ELSE '[]'::jsonb END
            ) f WHERE i.created_at >= %s AND i.created_at < %s AND i.policy_hits = '[]'::jsonb
            ) SELECT category, count(DISTINCT message_id), count(DISTINCT id)
            FROM category_hits WHERE category IS NOT NULL GROUP BY 1 ORDER BY 3 DESC, 1""",
            [start, end, start, end])
        raw = cursor.fetchall()
    names = dict(Category.objects.filter(pk__in=[r[0] for r in raw]).values_list("pk", "name"))
    return policies, [{"id": k, "name": names.get(k, k), "messages": m, "count": c} for k, m, c in raw]

MAIL_WORK_KINDS = (
    "analysis.analyze", "ingestion.parse", "extraction.extract", "ocr.complete",
    "detection.detect", "analysis.grouped", "neural.grouped", "llm.grouped",
    "semantic.detect", "ml.infer", "neural.infer", "policy.evaluate",
)
OUTCOMES = ("clean", "low", "medium", "high", "pending")


def live_queue():
    """Unique existing messages across all dates; RUNNING takes precedence."""
    from pipeline.models import WorkItem

    jobs = WorkItem.objects.filter(kind__in=MAIL_WORK_KINDS, status__in=("PENDING", "RUNNING"),
                                   payload__has_key="message_id").annotate(
        mail_key=KeyTextTransform("message_id", "payload")
    ).exclude(mail_key__isnull=True)
    active = jobs.values("mail_key")
    running = jobs.filter(status="RUNNING").values("mail_key")
    return Message.objects.filter(pk__in=active).aggregate(
        queued=Count("pk", filter=~Q(pk__in=running)),
        running=Count("pk", filter=Q(pk__in=running)),
    )


def live_completed(now, recent, minute_ago):
    """Saved pipeline-triggered policy results, not incident creation or job attempts.

    Keep the last result for each message in each UTC minute, and separately
    in the rolling 60-second window. Policy-only batch/delivery reevaluations,
    superseded evaluations and preliminary before-inference jobs are excluded.
    Incomplete saved evaluations are real results, not a claim of full analysis.
    Only scalar assessment fields are read, never originals/evidence.
    """
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT bucket, outcome, count(*) FROM (
              WITH recent_results AS (
                SELECT ar.message_id, w.finished_at, w.id,
                  date_trunc('minute', w.finished_at) AS bucket,
                  CASE
                    WHEN COALESCE(e.settings_snapshot->>'dlp_status',
                           CASE WHEN ar.message_status = 'ANALYZED'
                             AND e.settings_snapshot #>> '{incident_assessment,incomplete}' = 'false'
                             THEN 'ANALYZED' ELSE 'UNKNOWN' END) <> 'ANALYZED'
                      OR jsonb_typeof(e.settings_snapshot #> '{incident_assessment,risk}') IS DISTINCT FROM 'number'
                      THEN 'pending'
                    WHEN (e.settings_snapshot #>> '{incident_assessment,risk}')::numeric >= %s THEN 'high'
                    WHEN (e.settings_snapshot #>> '{incident_assessment,risk}')::numeric >= %s THEN 'medium'
                    WHEN w.output->>'matches' = '0'
                      AND e.settings_snapshot #>> '{incident_assessment,previous_risk}' IS NULL
                      AND (e.settings_snapshot #>> '{incident_assessment,risk}')::numeric = 0 THEN 'clean'
                    ELSE 'low'
                  END AS outcome
                FROM mice_work_items w
                JOIN mice_policy_evaluations e ON e.job_id = w.id
                JOIN mice_analysis_revisions ar ON ar.id = e.analysis_id
                WHERE w.status = 'DONE' AND w.kind = 'policy.evaluate'
                  AND w.finished_at >= %s AND w.finished_at < %s
                  AND w.output->>'evaluation_complete' = 'true'
                  AND split_part(w.deduplication_key, ':', 3) IN ('analysis','semantic','inference','grouped')
              ), minute_results AS (
                SELECT DISTINCT ON (bucket, message_id) bucket, message_id, outcome
                FROM recent_results ORDER BY bucket, message_id, finished_at DESC, id DESC
              ), rolling_results AS (
                SELECT DISTINCT ON (message_id) message_id, outcome
                FROM recent_results WHERE finished_at >= %s
                ORDER BY message_id, finished_at DESC, id DESC
              )
              SELECT bucket, outcome FROM minute_results
              UNION ALL
              SELECT NULL, outcome FROM rolling_results
            ) results GROUP BY bucket, outcome ORDER BY bucket NULLS LAST
        """, [HIGH_RISK, MEDIUM_RISK, recent, now, minute_ago])
        rows = cursor.fetchall()
    rates = dict.fromkeys(OUTCOMES, 0)
    buckets = {}
    for bucket, outcome, count in rows:
        if bucket is None:
            rates[outcome] = count
        else:
            stamp = utc_stamp(bucket)
            buckets[stamp] = buckets.get(stamp, 0) + count
    return rates, [{"t": stamp, "count": count} for stamp, count in sorted(buckets.items())]


def live_activity(now, recent):
    minute_ago = now - timedelta(seconds=60)
    directions = {row["key"]: row["count"] for row in direction_rows(cohort(minute_ago, now))}
    smtp = MailEvent.objects.filter(source="smtp", created_at__gte=minute_ago, created_at__lt=now).count()
    from pipeline.rejections import smtp_rejections
    rejected = smtp_rejections().filter(created_at__gte=minute_ago, created_at__lt=now).count()
    outcomes, completed = live_completed(now, recent, minute_ago)
    return {
        "window_seconds": 60, "received": sum(directions.values()), "smtp_receipts": smtp,
        "smtp_rejected": rejected,
        "directions": directions, "completed": sum(outcomes.values()), "outcomes": outcomes,
        "queue": live_queue(), "completion_series": completed,
    }


def snapshot(now):
    # The application's frozen legacy schema stores naive UTC timestamps.
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    recent = now - timedelta(minutes=60)
    messages = cohort(today, now)
    flow = flow_counts(messages)
    series = time_series(Message.objects.filter(created_at__gte=recent, created_at__lt=now), TruncMinute)
    incidents = Incident.objects.filter(created_at__gte=recent, created_at__lt=now)
    incident_series = time_series(incidents, TruncMinute)
    events = []
    from records.dlp_completeness import cycle_states
    from records.processing_status import describe, latest_jobs
    recent_messages = list(Message.objects.filter(created_at__gte=recent, created_at__lt=now)
                           .only("pk", "created_at", "status", "content_id").order_by("-created_at", "-pk")[:10])
    cycles, jobs = cycle_states(recent_messages), latest_jobs(recent_messages)
    for row in recent_messages:
        events.append({"id": "mail:" + row.pk, "time": utc_stamp(row.created_at), "kind": "MAIL", "label": "Письмо принято",
                       "detail": "Текущий статус: " + describe(row, jobs.get(row.pk), cycles.get(row.pk))["label"]})
    for row in incidents.order_by("-created_at", "-pk").values("pk", "created_at", "risk")[:10]:
        band = "HIGH" if row["risk"] >= HIGH_RISK else "MEDIUM" if row["risk"] >= MEDIUM_RISK else "LOW"
        events.append({"id": "incident:" + row["pk"], "time": utc_stamp(row["created_at"]), "kind": band, "label": "Инцидент создан",
                       "detail": "Текущий сохранённый риск " + str(row["risk"]) + "/100"})
    from pipeline.models import WorkItem
    for row in WorkItem.objects.filter(status="RUNNING", started_at__gte=recent,
                                      started_at__lt=now,
                                      queue__in=("ocr", "analysis", "extraction", "ingestion")).order_by("-started_at", "-pk").values("pk", "started_at", "queue")[:8]:
        events.append({"id": "job:" + str(row["pk"]) + ":" + utc_stamp(row["started_at"]), "time": utc_stamp(row["started_at"]), "kind": "PROCESS",
                       "label": "Задание выполняется", "detail": row["queue"].upper()})
    return {"updated": utc_stamp(now), "start": utc_stamp(today), "flow": flow,
            "directions": direction_rows(messages), "traffic": series, "incidents": incident_series,
            "activity": live_activity(now, recent),
            "events": sorted(events, key=lambda e: e["time"], reverse=True)[:12]}

def statistics(start, end, originals=False, *, tab=None, shared=None):
    messages = cohort(start, end)
    incidents = Incident.objects.filter(created_at__gte=start, created_at__lt=end)
    days = (end - start).total_seconds() / 86400
    bucket = TruncHour if days <= 2 else TruncDay if days <= 120 else TruncWeek if days <= 730 else TruncMonth
    bucket_name = {TruncHour:"hour", TruncDay:"day", TruncWeek:"week", TruncMonth:"month"}[bucket]
    data = {"start": utc_stamp(start), "end": utc_stamp(end), "bucket": bucket_name}
    def component(name, calculate):
        if not shared:
            return calculate()
        from records.analytics_cache import shared_result
        return shared_result(shared[name], calculate)

    if tab in (None, "summary", "reports", "export"):
        flow = component("flow", lambda: flow_counts(messages))
        data.update(flow=flow, rate=round(100 * flow["with_incident"] / flow["total"], 2) if flow["total"] else 0)
    if tab != "violations":
        data["total"] = incidents.count()
    if tab != "investigations":
        data["policies"], data["categories"] = component("breakdown", lambda: saved_breakdown(start, end))
    if tab in (None, "summary", "reports"):
        data["timeline"] = time_series(incidents, bucket, True)
    if tab in (None, "summary"):
        data["directions"] = direction_rows(messages)
    if tab in (None, "summary", "violations", "export"):
        data["bands"] = band_counts(incidents)
    if tab in (None, "summary", "violations"):
        incident_directions = list(incidents.values("event__direction").annotate(count=Count("pk")))
        directions_risk = [{"key": k, "count": sum(r["count"] for r in incident_directions
                           if (r["event__direction"] == k if k != "UNKNOWN" else r["event__direction"] not in DIRECTIONS[:3]))} for k in DIRECTIONS]
        heat = list(incidents.annotate(day=ExtractIsoWeekDay("created_at", tzinfo=UTC), hour=ExtractHour("created_at", tzinfo=UTC))
                    .values("day", "hour").annotate(count=Count("pk")).order_by("day", "hour"))
        data.update(incident_directions=directions_risk, heat=heat)
    if tab in (None, "summary", "investigations"):
        decisions = Audit.objects.filter(action="incident_decision", created_at__gte=start, created_at__lt=end)
        closed = decisions.filter(details__status="CLOSED").exclude(details__before__status="CLOSED")
        data.update(created=time_series(incidents, bucket), closed=time_series(closed, bucket))
    if tab in (None, "investigations", "export"):
        data["statuses"] = [{"key": r["status"], "name": STATUS_LABELS.get(r["status"], r["status"]), "count": r["count"]}
                    for r in incidents.values("status").annotate(count=Count("pk")).order_by("-count", "status")]
    if tab in (None, "investigations"):
        analysts = [{"name": r["assignee_ref__username"] or "Не назначен", "count": r["count"]}
                    for r in incidents.filter(status__in=OPEN_STATUSES).values("assignee_ref__username").annotate(count=Count("pk")).order_by("-count")[:30]]
        data.update(analysts=analysts, open=incidents.filter(status__in=OPEN_STATUSES).count(),
                    false_positive=incidents.filter(status="FALSE_POSITIVE").count(), closed_count=closed.count())
    if tab in (None, "violations"):
        domains = []
        if originals:
            with connection.cursor() as cursor:
                cursor.execute("""SELECT lower(split_part(m.sender, '@', 2)), count(DISTINCT i.id)
                    FROM incidents i JOIN messages m ON m.id=i.message_id
                    WHERE i.created_at >= %s AND i.created_at < %s AND m.sender LIKE '%%@%%'
                    GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 15""", [start, end])
                domains = [{"name": n, "count": c} for n, c in cursor.fetchall() if n]
        data["domains"] = domains
    return data


def csv_response(filename):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="' + filename + '"'
    response["Cache-Control"] = "no-store"
    response.write("\ufeff")
    return response

def export_summary(data):
    response = csv_response("mice-security-report.csv")
    writer = csv.writer(response)
    def safe(value):
        return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else value
    def write(*values):
        writer.writerow([safe(v) for v in values])
    write("Период", data["start"], data["end"])
    write("Показатель", "Количество")
    for key, value in data["flow"].items(): write(key, value)
    write("Инциденты", data["total"])
    write("Доля писем с инцидентами, %", data["rate"])
    for key, value in data["bands"].items(): write(key.upper(), value)
    write("Политика", "Инциденты")
    for row in data["policies"]: write(row["name"], row["count"])
    write("Категория", "Письма", "Инцидентов")
    for row in data["categories"]: write(row["name"], row["messages"], row["count"])
    write("Статус расследования", "Количество")
    for row in data["statuses"]: write(row["name"], row["count"])
    return response

def dashboard(request):
    from records.workspace import access
    forbidden = access(request)
    if forbidden is not None:
        return forbidden
    from records.analytics_cache import aggregate, cache_key
    now = timezone.now()
    live_poll = request.GET.get("live_data") == "1"
    dates = resolve_period(request)
    start, end = period_bounds(dates, now)
    tab = "live" if live_poll else request.GET.get("tab", "summary")
    if tab not in TABS:
        tab = "summary"
    export = None if live_poll else request.GET.get("export")
    if export == "timeline":
        from records.analytics import incident_timeline, export_timeline
        response = export_timeline(incident_timeline(
            Incident.objects.filter(created_at__gte=start, created_at__lt=end), end-start <= timedelta(days=2)))
        response["Cache-Control"] = "no-store"
        return response
    if export == "summary":
        tab = "export"

    originals = request.user.has_perm("identity.view_originals")
    if tab == "live":
        period = now.date().isoformat()
        lifetime = 4
    else:
        period = dates.urlencode()
        lifetime = 240 if dates["range"] == "custom" else 15

    # Never splice rolling windows with different exact cutoffs.
    reuse = tab in ("summary", "reports", "violations") and dates["range"] == "custom"
    shared = {} if reuse else None
    key = cache_key(tab, period, request.user, shared=shared)

    def calculate():
        return snapshot(now) if tab == "live" else statistics(start, end, originals, tab=tab, shared=shared)

    wait = tab == "export" or (live_poll and not request.headers.get("X-MICE-Period-Poll"))
    entry, updating = aggregate(key, lifetime, calculate, wait=wait, live=tab == "live")
    if tab == "export":
        return export_summary(entry["data"])
    if live_poll:
        response = JsonResponse(entry["data"] if entry else {}, status=202 if updating else 200)
    else:
        fragment = request.GET.get("aggregates") == "1" and request.headers.get("HX-Request")
        response = render(request, "records/_analytics_data.html" if fragment else "records/overview.html", {
            "analytics": True, "dashboard_tab": tab, "updating": updating,
            "dashboard_json": json.dumps(entry["data"], cls=DjangoJSONEncoder) if entry else None,
            "updated": timezone.datetime.fromtimestamp(entry["updated"], UTC) if entry else None,
            "date_query": dates.urlencode(), "dashboard_url": reverse("analytics-page"),
        })
    response["Cache-Control"] = "no-store"
    return response
