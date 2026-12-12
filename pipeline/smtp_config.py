"""Validated SMTP intake configuration stored in the native Setting table."""
import ipaddress
import re

from django.conf import settings
from records.models import Setting

MIB = 1024**2
CONFIG_KEY = "smtp_intake"
STATUS_KEY = "smtp_intake_status"
STATUS_TTL = 20


def parse_networks(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("Invalid source networks")
    tokens = [item for item in re.split(r"[,\s]+", value.strip()) if item]
    if len(tokens) > 128:
        raise ValueError("Too many source networks")
    result = []
    for token in tokens:
        network = ipaddress.ip_network(token, strict=False)
        if network.prefixlen == 0:
            raise ValueError("Unrestricted source networks are not allowed")
        if network not in result:
            result.append(network)
    return tuple(result)


def defaults():
    return {
        "enabled": True,  # The separate Compose profile is the deployment gate.
        "networks": settings.MICE_SMTP_NETWORKS,
        "max_bytes": settings.MICE_MAX_MESSAGE_BYTES,
        "starttls": False,
        "internal_domains": settings.MICE_INTERNAL_DOMAINS,
    }


def validate(values):
    if not isinstance(values, dict):
        raise ValueError("Invalid SMTP configuration")
    result = defaults() | values
    if type(result["enabled"]) is not bool or type(result["starttls"]) is not bool:
        raise ValueError("Invalid SMTP switch")
    networks = parse_networks(result["networks"])
    if result["enabled"] and not networks:
        raise ValueError("An enabled collector needs trusted source networks")
    size = result["max_bytes"]
    if type(size) is not int or not 1 <= size <= settings.MICE_MAX_MESSAGE_BYTES:
        raise ValueError("Invalid SMTP message size")
    return {
        "enabled": result["enabled"], "networks": ", ".join(map(str, networks)),
        "max_bytes": size, "starttls": result["starttls"],
        "internal_domains": parse_domains(result['internal_domains']),
    }


def parse_domains(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError('Invalid internal domains')
    result = []
    for token in re.split(r'[,\s;]+', value.strip()):
        if not token:
            continue
        try:
            domain = token.lstrip('@').rstrip('.').encode('idna').decode('ascii').lower()
        except UnicodeError as exc:
            raise ValueError('Invalid internal domain') from exc
        if (len(domain) > 253 or not domain or any(not re.fullmatch(
                r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in domain.split('.'))):
            raise ValueError('Invalid internal domain')
        if domain not in result:
            result.append(domain)
    if len(result) > 128:
        raise ValueError('Too many internal domains')
    return ', '.join(result)


def internal_domains():
    """Direction setting is independent of SMTP enablement and source transport."""
    row = Setting.objects.filter(pk=CONFIG_KEY).first()
    return parse_domains((row.value if row else {}).get('internal_domains', settings.MICE_INTERNAL_DOMAINS))


def configuration():
    row = Setting.objects.filter(pk=CONFIG_KEY).first()
    return validate(row.value if row else {})
