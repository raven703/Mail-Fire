"""Adapters for the existing native PII detectors.

Native algorithms remain the source of truth. Rule parameters narrow their
results; they never silently relax checksum or passport context validation.
The optional cache belongs to one analysis, not a process-wide PII cache.
"""
import re

from app.detectors import TEXT_RULES, detect
from app.advanced_detectors import pii

DETECTOR_CODES = frozenset({"INN", "RU_SNILS", "RU_PASSPORT", "PHONE", "EMAIL"})
STATIC_CODES = frozenset(row[0] for row in TEXT_RULES)
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


def validate(config):
    if not isinstance(config, dict):
        raise ValueError("Ожидаются параметры встроенного детектора")
    detector = config.get("detector")
    if not isinstance(detector, str) or detector not in DETECTOR_CODES:
        raise ValueError("Выберите встроенный детектор")
    fields = {
        "INN": {"inn_lengths"},
        "RU_SNILS": {"confirmed_only"},
        "RU_PASSPORT": set(),
        "PHONE": {"phone_prefixes"},
        "EMAIL": {"email_domains", "exclude_domains"},
    }[detector]
    if set(config) - fields - {"detector", "independent_detection", "exclude_phrases"}:
        raise ValueError("Неизвестный параметр встроенного детектора")
    result = {"detector": detector}
    if detector == "INN":
        lengths = config.get("inn_lengths", [10, 12])
        if (not isinstance(lengths, list) or not lengths or
                any(type(n) is not int or n not in (10, 12) for n in lengths)):
            raise ValueError("Выберите длину ИНН: 10 или 12 цифр")
        result["inn_lengths"] = sorted(set(lengths))
    elif detector == "RU_SNILS":
        confirmed = config.get("confirmed_only", False)
        if type(confirmed) is not bool:
            raise ValueError("Некорректный режим контрольной суммы СНИЛС")
        result["confirmed_only"] = confirmed
    elif detector == "PHONE":
        prefixes = config.get("phone_prefixes", ["+7", "8"])
        if (not isinstance(prefixes, list) or not prefixes or
                any(not isinstance(p, str) or p not in ("+7", "8") for p in prefixes)):
            raise ValueError("Выберите поддерживаемый префикс телефона")
        result["phone_prefixes"] = sorted(set(prefixes))
    elif detector == "EMAIL":
        for key in ("email_domains", "exclude_domains"):
            domains = config.get(key, [])
            if (not isinstance(domains, list) or len(domains) > 100 or
                    any(not isinstance(d, str) or len(d) > 253 or not _DOMAIN.fullmatch(d.strip().lower())
                        for d in domains)):
                raise ValueError("Укажите корректные домены электронной почты")
            result[key] = sorted({d.strip().lower() for d in domains})
    excludes = config.get("exclude_phrases", [])
    if (not isinstance(excludes, list) or len(excludes) > 30 or
            any(not isinstance(p, str) or not 3 <= len(p.strip()) <= 120 for p in excludes)):
        raise ValueError("Фразы исключения: 3–120 символов, не более 30")
    result["exclude_phrases"] = sorted({p.strip() for p in excludes})
    return result


def _raw_matches(text, detector):
    if detector in STATIC_CODES:
        return detect(text, disabled=STATIC_CODES - {detector})
    return pii(text, disabled=DETECTOR_CODES - {detector})


def _domain_matches(domain, patterns):
    return any(domain == pattern or domain.endswith("." + pattern) for pattern in patterns)


def matches(text, config, *, cache=None):
    """Return original detector evidence with independent per-rule filters."""
    options = validate(config)
    detector = options["detector"]
    key = (text, detector)
    if cache is None:
        raw = _raw_matches(text, detector)
    else:
        if key not in cache:
            cache[key] = _raw_matches(text, detector)
        raw = cache[key]
    result = []
    for hit in raw:
        value = text[hit["start"]:hit["end"]]
        if detector == "INN" and len(value) not in options["inn_lengths"]:
            continue
        if detector == "RU_SNILS" and options["confirmed_only"] and not hit.get("checksum_valid"):
            continue
        if detector == "PHONE" and not value.startswith(tuple(options["phone_prefixes"])):
            continue
        if detector == "EMAIL":
            domain = value.rsplit("@", 1)[-1].lower()
            allowed = options["email_domains"]
            if (allowed and not _domain_matches(domain, allowed)) or _domain_matches(domain, options["exclude_domains"]):
                continue
        if options["exclude_phrases"]:
            from app.text_match import excluded
            if excluded(text, hit["start"], hit["end"], options["exclude_phrases"]):
                continue
        result.append(dict(hit))
    return result
