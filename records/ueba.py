"""Bounded daily feature collection and scoring for scoped MICE mail metadata.

No calls from the DLP hot path, no original blobs, no LDAP bind. Checkpoints
and job ownership are committed together; one observation per scoped entity
per distinct stored Message. The first implementation scores provisional
current-day totals and closed historical days separately.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta
import hashlib
import hmac
from ipaddress import ip_address
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Case, F, JSONField, Q, Sum, Value, When
from django.db.models.functions import Lower
from django.utils import timezone

from records.communications import canonical, contacts
from records.models import (Address, Attachment, Incident, MailEvent, Message, Setting,
                            UebaDaily, UebaDay, UebaObservation, UebaProfile, UebaSignal)
from records.ueba_config import KEY, active, defaults, with_registry
from records.ueba_engine import FEATURES, forest_signals, statistical_signals

COLLECT_BATCH = 600
SCORE_BATCH = 30
MAX_PEERS = 10000
MANUAL_KINDS = {"service", "shared", "group"}
COUNTERS = ("incoming", "incoming_spam", "incoming_auto", "outgoing", "external_outgoing",
            "attachment_bytes", "off_hours", "dlp")


def local_day(now, config):
    return now.astimezone(ZoneInfo(config["timezone"])).date()


def day_bounds(day, config):
    zone = ZoneInfo(config["timezone"])
    return (datetime.combine(day, time.min, tzinfo=zone),
            datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone))


def inside(email, domains):
    try:
        domain = email.rpartition("@")[2].rstrip(".").encode("idna").decode("ascii").lower()
        return bool(domain and domain in domains)
    except UnicodeError:
        return False


def header(headers, name):
    if not isinstance(headers, dict):
        return ""
    matches = [value for key, value in headers.items() if isinstance(key, str) and key.casefold() == name.casefold()]
    if len(matches) != 1:
        return ""
    value = matches[0]
    if isinstance(value, (tuple, list)):
        value = value[0] if len(value) == 1 else ""
    return value.strip() if isinstance(value, str) else ""


def trusted_peer(event, peers):
    if event["source"] != "smtp" or not isinstance(event["envelope"], dict):
        return False
    try:
        return str(ip_address(event["envelope"].get("peer", ""))) in peers
    except (ValueError, TypeError):
        return False


def inbound_spam(headers, trusted):
    if not trusted:
        return False
    for name in ("X-Spam-Status", "X-Spam-Flag"):
        value = header(headers, name).casefold().replace(",", " ").split()
        if value and value[0] == "yes":
            return True
    return False


def peer_digest(email):
    return hmac.new(settings.SECRET_KEY.encode(), ("mice/ueba/peer/v1:" + email).encode(), hashlib.sha256).hexdigest()


def scoped_entity(email, candidates, config):
    if not inside(email, config["domains"]):
        return None
    address = candidates[0] if len(candidates) == 1 else None
    if address and address.kind == "external":
        return None
    if address and address.kind in MANUAL_KINDS:
        if not config["include_service"]:
            return None
        return {"key": "address:" + email, "identity_id": None, "label": email,
                "department": "", "kind": address.kind}
    if address and address.identity_id:
        if not config["include_employees"] or not address.identity.active:
            return None
        return {"key": "employee:" + address.identity_id, "identity_id": address.identity_id,
                "label": address.identity.name[:320], "department": address.identity.department[:200],
                "kind": "employee"}
    if not config["include_unlinked"]:
        return None
    return {"key": "address:" + email, "identity_id": None, "label": email, "department": "", "kind": "address"}


def empty_values():
    return {key: 0 for key in COUNTERS}


def merge_peers(existing, incoming):
    result = set(existing) | set(incoming)
    overflow = len(result) > MAX_PEERS
    # Deterministic bound. A truncated set is explicitly ineligible for
    # peer-based training/detection, never silently treated as a small count.
    return sorted(result)[:MAX_PEERS], overflow


def message_features(sender, recipients, entities, *, trusted, headers, attached_bytes, incident, stamp, config):
    """Deduplicate by entity, not by recipient alias or To/Cc/Bcc occurrence."""
    sender = canonical(sender)
    recipients = contacts(recipients if isinstance(recipients, list) else [])
    scoped_sender = entities.get(sender)
    recipient_entities = {entities[address]["key"]: entities[address] for address in recipients if entities.get(address)}
    result = {}
    if scoped_sender:
        corporate = config.get("available_domains") or config["domains"]
        external = {peer_digest(address) for address in recipients if not inside(address, corporate)}
        timestamp = stamp.astimezone(ZoneInfo(config["timezone"]))
        out_of_hours = timestamp.weekday() >= 5 or not config["work_start"] <= timestamp.hour < config["work_end"]
        result[scoped_sender["key"]] = {"entity": scoped_sender,
            "values": {"outgoing": 1, "external_outgoing": int(bool(external)), "attachment_bytes": attached_bytes,
                       "off_hours": int(out_of_hours), "dlp": int(incident)}, "peers": external}
    # Incoming spam/automation are separate traffic counters. Neither inbound
    # volume nor spoofable automation headers enter the employee's ML vector.
    spam = config["exclude_spam"] and not scoped_sender and inbound_spam(headers, trusted)
    auto = header(headers, "Auto-Submitted").casefold() not in {"", "no"} or bool(header(headers, "List-Id"))
    for key, entity in recipient_entities.items():
        row = result.setdefault(key, {"entity": entity, "values": {}, "peers": set()})
        count_field = "incoming_spam" if spam else "incoming_auto" if auto else "incoming"
        row["values"][count_field] = 1
    return result


def collect(day, config, now=None):
    start, end = day_bounds(day.date, config)
    queryset = Message.objects.filter(created_at__gte=start, created_at__lt=end).only(
        "id", "sender", "recipients", "headers", "created_at", "status").order_by("created_at", "pk")
    if day.cursor_at:
        queryset = queryset.filter(Q(created_at__gt=day.cursor_at) |
                                   Q(created_at=day.cursor_at, pk__gt=day.cursor_pk))
    messages = list(queryset[:COLLECT_BATCH])
    # An empty tail after a full batch is not an empty day. Never skip
    # publication of zeroes and signal repair for previously observed days.
    if not messages and not day.cursor_at and not day.processed and not day.unparsed:
        previous = UebaObservation.objects.filter(day=day)
        if not previous.exists() and not UebaDaily.objects.filter(day=day).exists():
            day.updated_at = timezone.now()
            day.closed = day.date < local_day(now or day.updated_at, config)
            day.stage, day.score_after = "complete", 0
            day.save(update_fields=["updated_at", "closed", "stage", "score_after"])
            return 0
        # The regular maintenance pass continues cleanup in bounded batches.
        stale = previous.exclude(message_id__in=Message.objects.values("pk")).values("pk")[:COLLECT_BATCH]
        UebaObservation.objects.filter(pk__in=stale).delete()
        day.score_after = -1
    ids = [msg.pk for msg in messages]
    envelopes = defaultdict(set)
    peers = set(config["trusted_peers"])
    trusted = set()
    for event in MailEvent.objects.filter(message_id__in=ids, source="smtp").values("message_id", "source", "envelope"):
        envelope = event["envelope"] if isinstance(event["envelope"], dict) else {}
        recipients = envelope.get("rcpt_tos", [])
        if isinstance(recipients, list):
            envelopes[event["message_id"]].update(contacts(recipients))
        if trusted_peer(event, peers):
            trusted.add(event["message_id"])
    for msg in messages:
        msg.recipients = sorted(set(contacts(msg.recipients if isinstance(msg.recipients, list) else [])) | envelopes[msg.pk])
    emails = {email for msg in messages for email in (canonical(msg.sender), *contacts(
        msg.recipients if isinstance(msg.recipients, list) else [])) if inside(email, config["domains"])}
    known = defaultdict(list)
    email_list = sorted(emails)
    for position in range(0, len(email_list), 4000):
        for address in Address.objects.annotate(canonical_email=Lower("email")).filter(
                canonical_email__in=email_list[position:position + 4000]).select_related("identity"):
            known[address.canonical_email].append(address)
    entities = {email: scoped_entity(email, known[email], config) for email in emails}
    observations = {item.message_id: item for item in UebaObservation.objects.filter(day=day, message_id__in=ids)}
    new_observations, changed_observations = [], []
    attachments = dict(Attachment.objects.filter(message_id__in=ids).values("message_id")
                       .annotate(size=Sum("blob_sha_ref__size")).values_list("message_id", "size"))
    incidents = set(Incident.objects.filter(message_id__in=ids).exclude(status="FALSE_POSITIVE")
                    .values_list("message_id", flat=True))
    from pipeline.models import WorkItem
    unresolved = set(WorkItem.objects.filter(kind__in=["ingestion.parse", "analysis.analyze"],
        payload__message_id__in=ids).exclude(status="DONE").values_list("payload__message_id", flat=True))
    grouped = {}
    for message in messages:
        sender = canonical(message.sender)
        recipient_list = contacts(message.recipients if isinstance(message.recipients, list) else [])
        scoped = any(inside(email, config["domains"]) for email in (sender, *recipient_list))
        if (not sender and (scoped or not recipient_list)) or ((message.status == "PENDING" or message.pk in unresolved) and scoped):
            # An unknown or not-yet-parsed in-scope message is a coverage gap.
            # Known outside-to-outside traffic never contributes a profile.
            day.unparsed += 1
        observation = observations.get(message.pk)
        attributed = {email: entities.get(email) for email in (sender, *recipient_list)}
        if observation:
            for email, previous in observation.entities.items():
                # Previously unknown addresses may be explicitly linked later;
                # an established employee/service owner remains historical.
                if previous and previous["kind"] != "address":
                    attributed[email] = previous
        snapshot = {email: attributed.get(email) for email in (sender, *recipient_list) if inside(email, config["domains"])}
        profile_keys = sorted({entity["key"] for entity in snapshot.values() if entity})
        if observation:
            observation.entities = snapshot
            observation.profile_keys = profile_keys
            changed_observations.append(observation)
        else:
            new_observations.append(UebaObservation(day=day, message_id=message.pk, entities=snapshot, profile_keys=profile_keys))
        contributions = message_features(message.sender, message.recipients, attributed,
            trusted=message.pk in trusted, headers=message.headers, attached_bytes=attachments.get(message.pk) or 0,
            incident=message.pk in incidents, stamp=message.created_at, config=config)
        for key, contribution in contributions.items():
            current = grouped.setdefault(key, {"entity": contribution["entity"], "values": empty_values(),
                                               "peers": set(), "latest": message.created_at})
            for field, value in contribution["values"].items():
                current["values"][field] += value
            current["peers"], overflow = merge_peers(current["peers"], contribution["peers"])
            current["values"]["peer_overflow"] = bool(current["values"].get("peer_overflow") or overflow)
            current["latest"] = message.created_at
    profiles = {row.key: row for row in UebaProfile.objects.filter(generation=day.generation, key__in=grouped)}
    UebaProfile.objects.bulk_create([UebaProfile(generation=day.generation, **row["entity"])
                                     for key, row in grouped.items() if key not in profiles], batch_size=300)
    profiles = {row.key: row for row in UebaProfile.objects.filter(generation=day.generation, key__in=grouped)}
    daily = {row.profile_id: row for row in UebaDaily.objects.filter(day=day, profile_id__in=[p.pk for p in profiles.values()])}
    new_rows, changed_rows = [], []
    for key, data in grouped.items():
        profile = profiles[key]
        if profile.last_activity is None or profile.last_activity < data["latest"]:
            for field in ("identity_id", "label", "department", "kind"):
                setattr(profile, field, data["entity"][field])
            profile.last_activity = data["latest"]
        row = daily.get(profile.pk)
        is_new = row is None
        if is_new:
            row = UebaDaily(day=day, profile=profile, department=profile.department, values=empty_values())
        if row.sweep != day.sweep:
            row.pending_values, row.pending_peers, row.sweep = empty_values(), [], day.sweep
        for field, count in data["values"].items():
            row.pending_values[field] = row.pending_values.get(field, 0) + count
        combined, overflow = merge_peers(row.pending_peers, data["peers"])
        row.pending_peers = combined
        row.pending_values["peer_overflow"] = bool(row.pending_values.get("peer_overflow") or overflow)
        row.pending_values["external_contacts"] = len(combined)
        row.training_allowed = False
        (new_rows if is_new else changed_rows).append(row)
    UebaProfile.objects.bulk_update(list(profiles.values()), ["identity", "label", "department", "kind", "last_activity"], batch_size=300)
    UebaDaily.objects.bulk_create(new_rows, batch_size=300)
    UebaDaily.objects.bulk_update(changed_rows, ["pending_values", "pending_peers", "sweep", "training_allowed"], batch_size=300)
    UebaObservation.objects.bulk_create(new_observations, batch_size=300)
    UebaObservation.objects.bulk_update(changed_observations, ["entities", "profile_keys"], batch_size=300)
    if messages:
        day.cursor_at, day.cursor_pk = messages[-1].created_at, messages[-1].pk
        day.processed += len(messages)
        day.score_after = -1
    if len(messages) < COLLECT_BATCH:
        today = local_day(now or timezone.now(), config)
        if day.score_after < 0 or day.date < today:
            day.stage = "publishing"
            day.score_after = 0
            day.closed = day.date < today
        else:
            day.stage = "complete"
    day.updated_at = timezone.now()
    day.save()
    return len(messages)


def publish_rows(day):
    """One atomic SQL switch, no materialization of the day's employee rows."""
    count = UebaDaily.objects.filter(day=day).update(
        values=Case(When(sweep=day.sweep, then=F("pending_values")),
                    default=Value(empty_values(), output_field=JSONField())),
        peer_hashes=Case(When(sweep=day.sweep, then=F("pending_peers")),
                         default=Value([], output_field=JSONField())), training_allowed=False)
    day.score_after, day.stage = 0, "scoring"
    day.updated_at = timezone.now()
    day.save(update_fields=["stage", "score_after", "updated_at"])
    return count


def group_history(profile, day, config, department=None):
    department = profile.department if department is None else department
    if profile.kind != "employee" or not department:
        return []
    rows = UebaDaily.objects.filter(day__generation=day.generation, day__closed=True, day__stage="complete",
        day__date__lt=day.date, day__date__gte=day.date - timedelta(days=config["history_days"]),
        day__unparsed=0, training_allowed=True, profile__kind="employee", department=department
    ).exclude(profile=profile).order_by("-day__date", "profile_id").values("profile_id", "values")[:512]
    rows = list(rows)
    if len({row["profile_id"] for row in rows}) < 3:
        return []
    return [row["values"] for row in rows if row["values"].get("outgoing", 0)]


def training_ok(row):
    # No unresolved deviations, confirmed issues, unreviewed DLP incidents or
    # incomplete source coverage enter the normal reference set.
    return bool(row.day.closed and not row.day.unparsed and row.values.get("outgoing", 0)
                and not row.values.get("dlp", 0) and not row.values.get("peer_overflow")
                and not row.signals.filter(current=True).exclude(status="allowed").exists())


def score_rows(day, config):
    rows = list(UebaDaily.objects.filter(day=day, pk__gt=day.score_after).select_related("profile").order_by("pk")[:SCORE_BATCH])
    if not rows:
        day.stage = "complete"
        day.updated_at = timezone.now()
        day.save(update_fields=["stage", "updated_at"])
        return 0
    history = defaultdict(list)
    # Fetch all prior days for this bounded batch rather than N+1 per profile.
    for row in UebaDaily.objects.filter(profile_id__in=[r.profile_id for r in rows], day__generation=day.generation,
            day__closed=True, day__stage="complete", day__date__lt=day.date,
            day__date__gte=day.date - timedelta(days=config["history_days"])).select_related("day").order_by("day__date"):
        history[row.profile_id].append(row)
    groups = {}
    # Missing/repairing archive days cannot silently become a normal baseline.
    coverage_complete = not UebaDay.objects.filter(generation=day.generation, date__lt=day.date,
        date__gte=day.date - timedelta(days=config["history_days"])).filter(
        ~Q(stage="complete") | Q(unparsed__gt=0)).exists()
    now = timezone.now()
    for row in rows:
        profile = row.profile
        past = history[profile.pk]
        eligible = [r for r in past if r.training_allowed and not r.day.unparsed and r.values.get("outgoing", 0)] if coverage_complete else []
        seen = set()
        for item in eligible:
            seen, overflow = merge_peers(seen, item.peer_hashes)
            if overflow:
                break
        own = [r.values for r in eligible]
        # An entirely new entity is not assumed to know that all its contacts
        # are new. Learn the peer reference separately from the traffic count.
        known = len(own) >= 7 and len(seen) < MAX_PEERS and not any(r.values.get("peer_overflow") for r in eligible)
        row.values["new_external_known"] = known
        row.values["new_external"] = len(set(row.peer_hashes).difference(seen)) if known else 0
        reference, kind = own, "individual"
        if len(own) < 7 or sum(item.get("outgoing", 0) for item in own) < 30:
            group_key = (row.department, profile.pk)
            if group_key not in groups:
                groups[group_key] = group_history(profile, day, config, department=row.department)
            reference, kind = groups[group_key] if profile.kind == "employee" and coverage_complete else [], "department"
        # A matched weekday reference is preferable when enough examples
        # exist; otherwise use the complete individual sample.
        matching = [r.values for r in eligible if r.day.date.weekday() == day.date.weekday()]
        if kind == "individual" and len(matching) >= 7:
            reference = matching
        signals, stats = statistical_signals(row.values, reference, config["detectors"], kind) if row.values.get("outgoing") else ([], {})
        forest_state = {"status": "disabled"}
        if config["forest_enabled"] and row.values.get("outgoing"):
            ml_reference, ml_kind = own, "individual"
            if len(own) < 20 and profile.kind == "employee" and coverage_complete:
                ml_reference, ml_kind = group_history(profile, day, config, department=row.department), "department"
            ml, forest_state = forest_signals(row.values, ml_reference, sensitivity=config["forest_sensitivity"], reference=ml_kind)
            signals.extend(ml)
        # Re-scoring provisional days is idempotent and keeps reviewed history.
        existing = {s.detector: s for s in row.signals.all()}
        current = {signal["detector"] for signal in signals}
        for key, old in existing.items():
            if key not in current and old.current:
                old.current = False
                old.save(update_fields=["current"])
        for signal in signals:
            detector = signal.pop("detector")
            old = existing.get(detector)
            details = signal["details"]
            if old:
                if old.status == "allowed" and old.details.get("observed", old.details.get("raw_score")) != details.get("observed", details.get("raw_score")):
                    old.status, old.reviewed_at, old.reviewed_by = "new", None, ""
                for field, value in signal.items():
                    setattr(old, field, value)
                old.current, old.updated_at = True, now
                old.save()
            else:
                UebaSignal.objects.create(daily=row, detector=detector, **signal)
        row.training_allowed = training_ok(row)
        row.save(update_fields=["values", "training_allowed"])
        active_past = [r for r in past if r.values.get("outgoing", 0)]
        profile.observed_days = len(active_past)
        profile.observed_messages = sum(r.values.get("outgoing", 0) for r in active_past)
        profile.status = "ready" if len(own) >= 30 and sum(r.get("outgoing", 0) for r in own) >= 100 else (
            "preliminary" if len(own) >= 7 and sum(r.get("outgoing", 0) for r in own) >= 30 else "collecting")
        profile.score = max((signal["score"] for signal in signals), default=0) if (
            signals or (not day.unparsed and row.values.get("outgoing") and
                        (stats or forest_state["status"] == "ready"))) else None
        if profile.evaluated_day and profile.evaluated_day > day.date:
            continue
        profile.evaluated_day = day.date
        profile.baseline = {"reference": kind, "eligible_days": len(own), "statistics": stats, "forest": forest_state,
                            "eligible_messages": sum(r.get("outgoing", 0) for r in own),
                            "coverage_incomplete": bool(day.unparsed) or not coverage_complete, "provisional": not day.closed}
        profile.save(update_fields=["observed_days", "observed_messages", "status", "score", "evaluated_day", "baseline"])
    day.score_after = rows[-1].pk
    day.updated_at = now
    day.save(update_fields=["score_after", "updated_at"])
    return len(rows)


def archive_start(config, today):
    start = today - timedelta(days=config["history_days"])
    earliest = Message.objects.filter(created_at__gte=day_bounds(start, config)[0]).order_by("created_at").values_list("created_at", flat=True).first()
    return min(today, max(start, local_day(earliest, config))) if earliest else today


def next_day(config, now):
    generation = config["generation"]
    today = local_day(now, config)
    start = archive_start(config, today)
    days = UebaDay.objects.filter(generation=generation)
    pending = days.exclude(stage="complete").order_by("date").first()
    if pending:
        return pending
    prior_open = days.filter(date__lt=today, closed=False).order_by("date").first()
    if prior_open:
        restart_day(prior_open)
        return prior_open
    existing = set(days.filter(date__gte=start).values_list("date", flat=True))
    cursor = start
    while cursor <= today:
        if cursor not in existing:
            return UebaDay.objects.create(generation=generation, date=cursor)
        cursor += timedelta(days=1)
    repair = days.filter(date__lt=today, updated_at__lt=now - timedelta(minutes=10)).order_by("updated_at", "date").first()
    if repair:
        restart_day(repair)
        return repair
    current = days.filter(date=today, updated_at__lt=now - timedelta(minutes=2)).first()
    if current:
        restart_day(current)
        return current
    return None


def restart_day(day):
    day.stage, day.score_after = "collecting", -1
    day.cursor_at, day.cursor_pk, day.processed, day.unparsed = None, "", 0, 0
    day.sweep += 1
    day.updated_at = timezone.now()
    day.save()


def step(config, now=None):
    if not active(config):
        return {"status": "disabled"}
    now = now or timezone.now()
    day = next_day(config, now)
    if day is None:
        return {"status": "idle"}
    if day.stage == "collecting":
        count = collect(day, config, now)
    elif day.stage == "publishing":
        count = publish_rows(day)
    else:
        count = score_rows(day, config)
    return {"status": day.stage, "day": day.date.isoformat(), "processed": count, "unparsed": day.unparsed}


def maintain(job):
    from pipeline.services import finish, locked_current

    with transaction.atomic():
        locked_current(job.pk, job.token)
        # A settings lock serializes bounded steps, feedback and module
        # disabling. No attempt can persist progress after losing ownership.
        setting, _ = Setting.objects.get_or_create(pk=KEY, defaults={"value": defaults()})
        setting = Setting.objects.select_for_update().get(pk=KEY)
        key_id = peer_digest("key-generation")
        if setting.value.get("peer_key") != key_id:
            value = {**defaults(), **setting.value}
            if value.get("peer_key"):
                value["generation"] += 1
            value["peer_key"] = key_id
            setting.value = value
            setting.save(update_fields=["value"])
        config = with_registry({**defaults(), **setting.value})
        result = step(config)
        if active(config):
            cutoff = local_day(timezone.now(), config) - timedelta(days=config["retention_days"])
            old = list(UebaDay.objects.filter(date__lt=cutoff).order_by("date").values_list("pk", flat=True)[:1])
            UebaDay.objects.filter(pk__in=old).delete()
            orphaned = list(UebaProfile.objects.filter(days__isnull=True).values_list("pk", flat=True)[:300])
            UebaProfile.objects.filter(pk__in=orphaned).delete()
            old_hashes = list(UebaDaily.objects.exclude(day__generation=config["generation"]).exclude(
                peer_hashes=[], pending_peers=[]).values_list("pk", flat=True)[:300])
            UebaDaily.objects.filter(pk__in=old_hashes).update(peer_hashes=[], pending_peers=[], training_allowed=False)
            missing = list(UebaObservation.objects.exclude(message_id__in=Message.objects.values("pk"))
                           .values_list("pk", flat=True)[:300])
            UebaObservation.objects.filter(pk__in=missing).delete()
        # Fence again after CPU/SQL work; an expired attempt rolls everything back.
        locked_current(job.pk, job.token)
        finish(job.pk, job.token, result)
