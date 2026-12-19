"""Read-only runtime adapter, sent over stdin/exec; never installed in MICE."""

import hashlib
import json
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mice.settings")


def sanitize(value):
    """Exclude credentials even from nested user-supplied rule configuration."""
    if isinstance(value, dict):
        return {key: ("<redacted>" if any(word in key.lower() for word in
                ("password", "secret", "token", "credential", "api_key", "private_key", "url")) else sanitize(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    return value


def snapshot():
    from records.models import Category, CategoryRule, MLModel, Policy, Setting
    from pipeline.smtp_config import internal_domains

    # Do not export integrations, environment, passwords, model binaries or datasets.
    return sanitize({
        "categories": list(Category.objects.order_by("pk").values()),
        "rules": list(CategoryRule.objects.order_by("pk").values(
            "id", "category_id", "kind", "enabled", "risk", "inherit_risk", "config", "priority")),
        "policies": list(Policy.objects.order_by("priority", "pk").values(
            "id", "name", "version", "enabled", "archived", "shadow", "priority", "conditions")),
        "models": list(MLModel.objects.order_by("pk").values(
            "id", "name", "category_id", "engine", "active", "eligible", "artifact_sha256", "inference_config")),
        "settings": list(Setting.objects.filter(pk__in=["detectors", "ueba"]).order_by("pk").values()),
        "internal_domains": internal_domains(),
    })


def collect(prefix):
    from records.models import (Address, Blob, CommunicationEdge, Incident, MailEvent, MailThreadEntry,
                                Outbox, UebaObservation, UebaProfile, UebaSignal)

    # Reuse the existing observer, never its destructive inspect/clean/purge entry points.
    namespace = {"__name__": "test_lab_observer"}
    exec(OBSERVER, namespace)  # supplied by lab.bridge from the checked-out source
    messages = namespace["observe"](prefix)
    ids = {row["message_id"] for row in messages.values()}
    events = list(MailEvent.objects.filter(source="smtp", envelope__rcpt_tos__0__startswith=prefix)
                  .order_by("created_at", "pk").values("id", "message_id", "envelope"))
    incidents = list(Incident.objects.filter(message_id__in=ids).values("id", "message_id", "policy_hits", "status"))
    outbox = list(Outbox.objects.filter(incident__message_id__in=ids).values("id", "incident_id", "status", "attempts"))
    observations = list(UebaObservation.objects.filter(message_id__in=ids).values("message_id", "profile_keys"))
    keys = {key for row in observations for key in row["profile_keys"]}
    profiles = list(UebaProfile.objects.filter(key__in=keys).values("key", "status", "observed_days", "score"))
    signals = list(UebaSignal.objects.filter(daily__profile__key__in=keys, current=True)
                   .values("daily__profile__key", "detector", "score", "status"))
    from records.models import Message
    originals = list(Message.objects.filter(pk__in=ids).values("id", "original_sha_ref_id"))
    hashes = {row["sha"] for row in Blob.objects.filter(sha__in=[row["original_sha_ref_id"] for row in originals]).values("sha")}
    return {"messages": messages, "evidence": {
        "events": events, "incidents": incidents, "notifications": outbox,
        "originals": [{"message_id": row["id"], "sha256": row["original_sha_ref_id"],
                       "stored": row["original_sha_ref_id"] in hashes} for row in originals],
        "threads": list(MailThreadEntry.objects.filter(message_id__in=ids).values("message_id", "thread_id", "parent_ids")),
        "edges": list(CommunicationEdge.objects.filter(projection_id__in=ids).values("projection_id", "sender", "recipient")),
        "addresses": list(Address.objects.filter(email__endswith="@lab.invalid").values("email", "identity_id", "kind")),
        "ueba": {"observations": observations, "profiles": profiles, "signals": signals,
                 "note": "Неготовый профиль не является отрицательным результатом детектора; Date не задаёт историю."},
    }}


def main():
    import django
    django.setup()
    from django.core.serializers.json import DjangoJSONEncoder
    from django.db import connection, transaction

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        config = snapshot()
        if sys.argv[1] == "snapshot":
            result = config
        elif sys.argv[1] == "collect" and sys.argv[2].startswith("lab-"):
            result = collect(sys.argv[2])
            encoded = json.dumps(config, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            result["snapshot_sha256"] = hashlib.sha256(encoded).hexdigest()
        else:
            raise ValueError("Only snapshot and scoped collect are allowed")
    print(json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False))


if __name__ == "__main__":
    main()