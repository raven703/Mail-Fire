"""Incident email is metadata-only; SMTP transport and credentials live on the host."""
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.urls import reverse

from pipeline.services import enqueue, finish, locked_current
from pipeline.smtp_config import internal_domains
from records.models import Category, Outbox, Setting

KEY = "incident_email_notifications"
TEST_KIND = "notifications.test_email"
DESTINATION = "mailto:"
LEVELS = {"LOW": 0, "MEDIUM": 40, "HIGH": 70}
METHODS = {
    "visual": "визуальный детектор", "visual-reference": "визуальный детектор",
    "docsocr": "визуальный детектор", "ml": "модель", "supervised-ml": "модель",
    "custom-ml": "модель", "text": "проверка текста",
    "custom-keywords": "правило по ключевым словам",
    "custom-regex": "правило по регулярному выражению", "antivirus": "антивирус",
    "clamav": "антивирус", "semantic": "семантическая проверка",
}
PASSWORD_PATH = Path("/run/mice-secrets/incident-smtp-password")


def mailbox(value):
    if (not isinstance(value, str) or not value.isascii() or len(value) > 254
            or any(c.isspace() or ord(c) < 33 for c in value)):
        raise ValueError("Invalid address")
    try:
        validate_email(value)
    except ValidationError:
        raise ValueError("Invalid address") from None
    local, domain = value.rsplit("@", 1)
    if not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~.-]+", local):
        raise ValueError("Invalid address")
    return local + "@" + domain.lower()


def internal_mailbox(value):
    value = mailbox(value)
    host = value.rsplit("@", 1)[1]
    if not any(host == domain or host.endswith("." + domain) for domain in internal_domains().split(", ")):
        raise ValueError("Recipient outside configured internal domains")
    return value


def configuration():
    value = Setting.objects.filter(pk=KEY).values_list("value", flat=True).first()
    value = value if isinstance(value, dict) else {}
    level = value.get("minimum", "HIGH")
    return {"enabled": value.get("enabled") is True,
            "recipient": value.get("recipient", "") if isinstance(value.get("recipient"), str) else "",
            "minimum": level if isinstance(level, str) and level in LEVELS else "HIGH"}


def severity(risk):
    return "HIGH" if risk >= LEVELS["HIGH"] else "MEDIUM" if risk >= LEVELS["MEDIUM"] else "LOW"


def _clean(value):
    return " ".join(value.split())[:100]


def incident_notice(incident):
    config = configuration()
    if not config["enabled"] or incident.risk < LEVELS[config["minimum"]]:
        return
    try:
        address = internal_mailbox(config["recipient"])
    except (ValueError, KeyError, TypeError):
        return
    identifiers = sorted({item["category"] for item in incident.findings if isinstance(item.get("category"), str)})[:20]
    names = dict(Category.objects.filter(pk__in=identifiers).values_list("pk", "name"))
    # Build from configured category metadata and fixed labels, not detector text or raw email.
    categories = [{"name": _clean(names.get(key, key)), "methods": sorted({
        METHODS[item["source"]] for item in incident.findings
        if item.get("category") == key and isinstance(item.get("source"), str) and item["source"] in METHODS
    })} for key in identifiers if key in names]
    notice, _ = Outbox.objects.get_or_create(
        incident=incident, destination=DESTINATION + address,
        defaults={"payload": {"incident_id": incident.pk, "incident_number": incident.display_number,
                              "severity": severity(incident.risk), "time": incident.created_at.isoformat(),
                              "categories": categories}},
    )
    enqueue("notifications.deliver", {"outbox_id": notice.pk}, f"notification:{notice.pk}", max_attempts=8)


def _origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")
            or any(c.isspace() or ord(c) < 33 for c in value) or "\\" in value
            or "%" in parsed.netloc or parsed.port == 0):
        raise ValueError("Invalid deployment HTTPS origin")
    return value.rstrip("/")


def _transport():
    host = os.environ.get("MICE_INCIDENT_SMTP_HOST", "")
    mode = os.environ.get("MICE_INCIDENT_SMTP_TLS", "") or "starttls"
    port = int(os.environ.get("MICE_INCIDENT_SMTP_PORT", "") or (465 if mode == "tls" else 587))
    if (not host or any(c.isspace() or ord(c) < 33 for c in host) or "/" in host
            or mode not in {"starttls", "tls"} or not 1 <= port <= 65535):
        raise ValueError("Invalid deployment SMTP transport")
    sender = mailbox(os.environ.get("MICE_INCIDENT_SMTP_FROM", ""))
    username = os.environ.get("MICE_INCIDENT_SMTP_USER", "")
    return host, port, mode, sender, username


def _send(address, subject, body, identity):
    host, port, mode, sender, username = _transport()
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, address, subject
    message["Message-ID"] = f"<mice-{identity}@" + sender.rsplit("@", 1)[1] + ">"
    message.set_content(body)
    password = None
    if username:
        with PASSWORD_PATH.open(encoding="utf-8") as secret:
            password = secret.read(8193).rstrip("\r\n")
        if not password or len(password) > 8192:
            raise ValueError("Invalid deployment SMTP credential file")
    context = ssl.create_default_context()
    if mode == "tls":
        connection = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
    else:
        connection = smtplib.SMTP(host, port, timeout=15)
    try:
        if mode == "starttls":
            connection.ehlo()
            connection.starttls(context=context)
            connection.ehlo()
        if username:
            connection.login(username, password)
        connection.send_message(message, from_addr=sender, to_addrs=[address])
    finally:
        # SMTP DATA acknowledgement is sufficient; a failed QUIT must not trigger a retry.
        connection.close()


def _current_recipient(address, *, test=False):
    config = configuration()
    if not test and not config["enabled"]:
        return False
    try:
        return address == internal_mailbox(config["recipient"])
    except (ValueError, KeyError, TypeError):
        return False


def deliver_notice(row):
    address = row.destination.removeprefix(DESTINATION)
    if not _current_recipient(address):
        return False
    payload = row.payload
    origin = _origin(os.environ.get("MICE_INCIDENT_BASE_URL", ""))
    link = origin + reverse("incident-detail", args=[payload["incident_id"]])
    subject = f"{payload['incident_number']} · {payload['severity']}"
    lines = [subject, f"Время: {payload['time']}", "Категории и причина:"]
    for category in payload["categories"]:
        methods = ", ".join(category["methods"]) or "совпадение по политике"
        lines.append(f"• {category['name']}: {methods}")
    if not payload["categories"]:
        lines.append("• Совпадение по политике; подробности в карточке.")
    lines.extend(["", "Карточка инцидента: " + link])
    _send(address, subject, "\n".join(lines), row.pk)
    return True


def deliver_test(job):
    address = job.payload["recipient"]
    allowed = _current_recipient(address, test=True)
    if allowed:
        _send(address, "MICE · тест уведомлений", "Проверка доставки уведомлений MICE.", job.pk)
    with transaction.atomic():
        locked_current(job.pk, job.token)
        finish(job.pk, job.token, {"delivered": allowed, "cancelled": not allowed})
