"""Header-only exclusion for explicitly trusted, identity-validating SMTP peers."""
import re
from email import policy
from email.errors import MessageError
from email.parser import BytesHeaderParser
from ipaddress import ip_address

KEY = "mail_analysis_exclusions"
PEERS_KEY = "mail_exclusion_trusted_peers"
MAX_RULES = 500
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
LOCAL = re.compile(r"[a-z0-9!#$%&'+/=?^_`{|}~.-]{1,64}", re.ASCII | re.IGNORECASE)


def domain(value):
    clean = value.strip().rstrip(".").encode("idna").decode("ascii").lower()
    if not 1 <= len(clean) <= 253 or not all(DOMAIN.fullmatch(x) for x in clean.split(".")):
        raise ValueError("Invalid domain")
    return clean


def mailbox(value):
    local, sep, host = value.strip().rpartition("@")
    if not sep or not LOCAL.fullmatch(local) or local.startswith(".") or local.endswith(".") or ".." in local:
        raise ValueError("Invalid mailbox")
    return local + "@" + domain(host)


def normalized_target(kind, value):
    if kind == "address":
        return mailbox(value)
    if kind == "domain":
        return domain(value)
    raise ValueError("Invalid exclusion type")


def trusted_peers(value):
    """No wildcard, CIDR, SMTP header, DNS or proxy-header trust."""
    try:
        return {ip_address(part.strip()) for part in value.split(",") if part.strip()}
    except ValueError:
        return set()


def _header_addresses(headers, names):
    addresses = []
    for name in names:
        values = headers.get_all(name, [])
        if len(values) > 1:
            raise ValueError("Multiple address headers")
        for value in values:
            if value.defects:
                raise ValueError("Defective address header")
            addresses.extend(mailbox(a.addr_spec) for a in value.addresses)
    return set(addresses)


def _headers(raw):
    # Read a bounded header only; never parse MIME or attachments here.
    head = raw[:65536]
    separator = re.search(br"\r?\n\r?\n", head)
    if not separator:
        raise ValueError("Missing or oversized header")
    headers = BytesHeaderParser(policy=policy.default).parsebytes(head[:separator.end()])
    if headers.defects:
        raise ValueError("Defective mail headers")
    return headers


def _mailboxes(raw, envelope):
    headers = _headers(raw)
    sender = mailbox(envelope["mail_from"])
    if _header_addresses(headers, ("From",)) != {sender} or len(headers["From"].addresses) != 1:
        raise ValueError("From is not the verified envelope sender")
    return sender, headers


def choose(raw, source, envelope, rules, peers):
    if source != "smtp" or not rules or not peers or not isinstance(envelope, dict):
        return {}
    try:
        if ip_address(envelope["peer"]) not in peers:
            return {}
        sender, headers = _mailboxes(raw, envelope)
        envelope_recipients = envelope.get("rcpt_tos")
        recipients = set()
        claimed = _header_addresses(headers, ("To", "Cc", "Bcc"))
        if isinstance(envelope_recipients, list) and 0 < len(envelope_recipients) <= 100:
            confirmed = {mailbox(a) for a in envelope_recipients}
            if claimed == confirmed:
                recipients = confirmed
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, MessageError, RecursionError):
        return {}

    def matching(address, role):
        target_domain = address.rsplit("@", 1)[1]
        return next((row for row in rules if isinstance(row, dict) and row.get("enabled") is True
                     and row.get("role") == role and
                     ((row.get("kind") == "address" and row.get("target") == address)
                      or (row.get("kind") == "domain" and row.get("target") == target_domain))), None)

    sender_rule = matching(sender, "sender")
    selected = [sender_rule] if sender_rule else [matching(a, "recipient") for a in sorted(recipients)]
    if not selected or not all(selected):
        return {}
    ids = {row["id"]: row for row in selected if isinstance(row.get("id"), str)}
    if not ids:
        return {}
    return {"rules": [{"id": key, "role": row["role"], "kind": row["kind"], "target": row["target"],
                       "comment": str(row.get("comment", ""))[:240]} for key, row in ids.items()]}


def intake_match(raw, source, envelope):
    from django.conf import settings
    from records.models import Setting

    if source != "smtp":
        return {}
    config = dict(Setting.objects.filter(pk__in=[KEY, PEERS_KEY]).values_list("pk", "value"))
    # An explicit empty override disables trust, even if the environment is populated.
    raw_peers = config.get(PEERS_KEY, settings.MICE_MAIL_EXCLUSION_TRUSTED_PEERS)
    peers = trusted_peers(raw_peers) if isinstance(raw_peers, str) else set()
    rules = config.get(KEY)
    return choose(raw, source, envelope, rules if isinstance(rules, list) else [], peers)


def exclusion_configuration():
    from app.detector_catalog import DETECTORS
    return {"explicit_native_rules": False, "settings": {
        "detectors": {key: False for key in DETECTORS}},
        "groups": [], "references": [], "inactive_categories": []}


def finish_excluded(job, message):
    """Persist ONLY mail headers and the original's exclusion audit snapshot.

    Both analysis routes call this before the parser. A concurrent ordinary
    delivery invalidates the candidate under the same message lock.
    """
    if not message.mail_exclusion or message.content_id:
        return False
    import hashlib
    import json
    from django.db import transaction
    from app.check_diagnostics import execution_diagnostics
    from pipeline.services import finish, locked_current
    from records.models import Address, Content, Message
    from policy_engine.service import request_evaluation

    candidate = message.mail_exclusion
    headers = _headers(bytes(message.original_sha_ref.data))
    sender = next(iter(_header_addresses(headers, ("From",))))
    recipients = sorted(_header_addresses(headers, ("To", "Cc", "Bcc")))
    config = exclusion_configuration()
    analysis = {
        "findings": [], "detector_candidates": [], "engine_errors": [],
        "skipped_checks": sorted(config["settings"]["detectors"]),
        "rule_checks": [], "extraction_checks": [], "normalization": {},
        "core_analysis_status": "ANALYZED", "analysis_generation": str(job.pk),
        "configuration_snapshot": config,
        "configuration_sha256": hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest(),
        "grouped_detection_pending": False, "semantic_body_length": 0,
        "body_representations": [], "mail_exclusion": {**candidate, "mode": "metadata_only"},
    }
    analysis["execution_diagnostics"] = execution_diagnostics(analysis)
    with transaction.atomic():
        locked_current(job.pk, job.token)
        message = Message.objects.select_for_update().get(pk=message.pk)
        if message.mail_exclusion != candidate or message.content_id:
            raise ScopeChanged("mail_exclusion_scope_changed")
        content, _ = Content.objects.get_or_create(
            normalized_sha=hashlib.sha256((str(job.pk) + "\\0mail-exclusion").encode()).hexdigest(),
            defaults={"text": "", "analysis": analysis, "version": "mail-exclusion-v1"})
        message.subject = str(headers.get("Subject", ""))
        message.sender, message.recipients = sender, recipients
        message.headers = {key: str(value) for key, value in headers.items()}
        message.content, message.status, message.error = content, "ANALYZED", None
        message.save(update_fields=["subject", "sender", "recipients", "headers", "content", "status", "error"])
        for address in {sender, *recipients}:
            Address.objects.get_or_create(email=address.lower())
        evaluation = request_evaluation(message.pk, "mail-exclusion:" + str(job.pk))
        finish(job.pk, job.token, {"content_id": content.pk, "attachment_ids": [],
                                  "policy_job_id": str(evaluation.pk), "status": "ANALYZED",
                                  "mail_excluded": True})
    return True


class ScopeChanged(ValueError):
    """A delivery outside the trusted scope arrived while a worker was active."""
