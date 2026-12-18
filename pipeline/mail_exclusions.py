"""Conservative DLP scope selection for a dedicated diagnostic SMTP peer."""
import re
from email import policy
from email.errors import MessageError
from email.parser import BytesHeaderParser
from ipaddress import ip_address

KEY = "mail_analysis_exclusions"
MAX_RULES = 500
SECURITY_ENGINES = {"antivirus", "prompt", "static_files"}
SECURITY_CATEGORIES = {"MALWARE", "PROMPT_INJECTION", "YARA", "OFFICE_MACRO"}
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


def _mailboxes(raw, envelope):
    # Read a bounded header only; never parse MIME or attachments here.
    head = raw[:65536]
    separator = re.search(br"\r?\n\r?\n", head)
    if not separator:
        raise ValueError("Missing or oversized header")
    headers = BytesHeaderParser(policy=policy.default).parsebytes(head[:separator.end()])
    if headers.defects:
        raise ValueError("Defective mail headers")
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
        if isinstance(envelope_recipients, list) and 0 < len(envelope_recipients) <= 100:
            claimed = _header_addresses(headers, ("To", "Cc", "Bcc"))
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

    peers = trusted_peers(settings.MICE_MAIL_EXCLUSION_TRUSTED_PEERS)
    if source != "smtp" or not peers or not settings.MICE_CLAMAV_HOST:
        return {}
    rules = Setting.objects.filter(pk=KEY).values_list("value", flat=True).first()
    return choose(raw, source, envelope, rules if isinstance(rules, list) else [], peers)


def analysis_configuration(candidate, configuration):
    """Use a security-only snapshot only while both core protections are enabled."""
    from django.conf import settings
    from records.models import Setting

    if candidate and settings.MICE_CLAMAV_HOST:
        from app.detector_catalog import DETECTORS
        current = Setting.objects.filter(pk="detectors").values_list("value", flat=True).first()
        if current is None or (isinstance(current, dict) and
                               current.get("antivirus", True) is True and current.get("prompt", True) is True):
            enabled = {key: key in SECURITY_ENGINES and (current or {}).get(key, True) is True
                       for key in DETECTORS}
            return {"explicit_native_rules": False, "settings": {"detectors": enabled},
                    "groups": [], "references": [], "inactive_categories": []}, candidate
    return configuration(), {}


class ScopeChanged(ValueError):
    """A delivery outside the trusted scope arrived while a worker was active."""
