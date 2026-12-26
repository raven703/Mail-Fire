"""Policy-defined detector scope; absence of settings keeps historical coverage."""

DIRECTION_CHOICES = (
    ("INBOUND", "Входящие"), ("OUTBOUND", "Исходящие"),
    ("INTERNAL", "Внутренние"), ("UNKNOWN", "Неопределённое направление"),
)
DIRECTIONS = frozenset(key for key, _ in DIRECTION_CHOICES)
NEURAL_KINDS = frozenset(("ml", "horizon", "llm"))


def validate_directions(value):
    if not isinstance(value, list) or not value or any(
            not isinstance(item, str) or item not in DIRECTIONS for item in value):
        raise ValueError("Выберите хотя бы одно допустимое направление письма.")
    return [key for key, _ in DIRECTION_CHOICES if key in value]


def category_allowed(category, direction):
    return not direction or direction in (category.get("mail_directions") or DIRECTIONS)


def rule_allowed(category, rule, direction):
    return not direction or direction in (
        rule.get("config", {}).get("mail_directions") or category.get("mail_directions") or DIRECTIONS)


def omission(category, rule, direction, document_id, text):
    if not rule_allowed(category, rule, direction):
        return "mail_direction_excluded"
    limit = rule.get("config", {}).get("max_attachment_chars", 0)
    if (rule["kind"] in NEURAL_KINDS and document_id not in {"subject", "body", "message"}
            and type(limit) is int and limit > 0 and len(text) > limit):
        return "attachment_rule_limit"
    return ""


def with_direction(config, sender, recipients):
    direction = classify_direction(sender, recipients, config.get("internal_domains", ""))
    # Standalone built-ins have no rule to override. Keep grouped categories
    # intact so rule-level overrides and group requirements are respected.
    excluded = [key for key, values in config.get("builtin_mail_directions", {}).items()
                if not category_allowed({"mail_directions": values}, direction)]
    return {**config, "mail_direction": direction,
            "inactive_categories": sorted(set(config.get("inactive_categories", [])) | set(excluded))}


def classify_direction(sender, recipients, internal_domains):
    """Conservative direction inference based only on message addresses.

    SMTP BCC collector recipient is not necessarily an original recipient.
    """
    domains = {d.strip().lower().lstrip("@") for d in internal_domains.split(",") if d.strip()}
    if not domains:
        return "UNKNOWN"

    def is_internal(address):
        address = (address or "").strip().lower()
        if address.count("@") != 1:
            return None
        domain = address.rsplit("@", 1)[1]
        return domain in domains or any(domain.endswith("." + d) for d in domains)

    src = is_internal(sender)
    dst = {is_internal(addr) for addr in recipients if addr}
    if src is None or not dst or None in dst:
        return "UNKNOWN"
    if src and False in dst:
        return "OUTBOUND"
    if not src and True in dst:
        return "INBOUND"
    if src and dst == {True}:
        return "INTERNAL"
    return "UNKNOWN"
