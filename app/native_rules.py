"""Adapters for existing native detectors.

Native algorithms remain the source of truth. Rule parameters narrow their
results; checksum relaxation requires explicit configuration. Passport context
validation always remains enabled.
The optional cache belongs to one analysis, not a process-wide PII cache.
"""
import re

from app.detectors import TEXT_RULES, detect
from app.advanced_detectors import pii
from app.detector_catalog import DETECTORS

STATIC_CODES = frozenset(row[0] for row in TEXT_RULES)
TEXT_CODES = STATIC_CODES | {"RU_SNILS", "RU_PASSPORT"}
DETECTOR_CODES = frozenset(code for _, _, codes in DETECTORS.values() for code in codes)


def enabled(detector, flags):
    return all(flags.get(key, True) for key, (_, _, codes) in DETECTORS.items() if detector in codes)


_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


def validate(config):
    if not isinstance(config, dict):
        raise ValueError("Ожидаются параметры встроенного детектора")
    detector = config.get("detector")
    if not isinstance(detector, str) or detector not in DETECTOR_CODES:
        raise ValueError("Выберите встроенный детектор")
    fields = {
        "INN": {"inn_lengths", "checksum"},
        "RU_SNILS": {"confirmed_only"},
        "RU_PASSPORT": set(),
        "PHONE": {"phone_prefixes"},
        "EMAIL": {"email_domains", "exclude_domains", "email_scope"},
    }.get(detector, set())
    common = {'detector', 'independent_detection', 'exclude_phrases', 'native_risk'}
    if detector in TEXT_CODES:
        common |= {'required_context', 'context_window'}
    if detector in {'PHONE', 'INN', 'RU_SNILS', 'RU_PASSPORT'}:
        common.add('formats')
    if set(config) - fields - common:
        raise ValueError("Неизвестный параметр встроенного детектора")
    result = {"detector": detector}
    if detector == "INN":
        lengths = config.get("inn_lengths", [10, 12])
        if (not isinstance(lengths, list) or not lengths or
                any(type(n) is not int or n not in (10, 12) for n in lengths)):
            raise ValueError("Выберите длину ИНН: 10 или 12 цифр")
        result["inn_lengths"] = sorted(set(lengths))
        checksum = config.get("checksum", True)
        if type(checksum) is not bool:
            raise ValueError("Некорректная проверка контрольной суммы")
        result['checksum'] = checksum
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
        scope = config.get('email_scope', 'all')
        if scope not in ('all', 'internal', 'external'):
            raise ValueError('Выберите область email')
        result['email_scope'] = scope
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
    formats = config.get('formats', ['compact', 'separated'])
    if not isinstance(formats, list) or not formats or any(f not in ('compact', 'separated') for f in formats):
        raise ValueError('Выберите форматы записи')
    if detector in {'PHONE', 'INN', 'RU_SNILS', 'RU_PASSPORT'}:
        result['formats'] = sorted(set(formats))
    context = config.get('required_context', [])
    if not isinstance(context, list) or len(context) > 30 or any(not isinstance(p, str) or not 3 <= len(p.strip()) <= 120 for p in context):
        raise ValueError('Контекст: до 30 фраз длиной 3–120 символов')
    if detector in TEXT_CODES:
        result['required_context'] = [p.strip() for p in context]
    window = config.get('context_window', 160)
    if type(window) is not int or not 20 <= window <= 2000:
        raise ValueError('Окно контекста: 20–2000 символов')
    if detector in TEXT_CODES:
        result['context_window'] = window
    native_risk = config.get('native_risk', False)
    if type(native_risk) is not bool:
        raise ValueError('Некорректный режим штатного риска')
    if native_risk:
        result['native_risk'] = True
    return result


def _raw_matches(text, detector, checksum=True):
    if detector in STATIC_CODES:
        if detector == 'INN' and not checksum:
            from app.detectors import VERSION
            pattern = next(row[1] for row in TEXT_RULES if row[0] == detector)
            return [dict(category=detector, source='text', version=VERSION, risk=60,
                         confidence=None, start=m.start(), end=m.end(), excerpt=m.group(),
                         reason='Контрольная сумма ИНН отключена', checksum_valid=False)
                    for m in re.finditer(pattern, text)]
        return detect(text, disabled=STATIC_CODES - {detector})
    return pii(text, disabled=DETECTOR_CODES - {detector})


def _domain_matches(domain, patterns):
    return any(domain == pattern or domain.endswith("." + pattern) for pattern in patterns)


def matches(text, config, *, cache=None, internal_domains=()):
    """Return original detector evidence with independent per-rule filters."""
    options = validate(config)
    if isinstance(internal_domains, str):
        internal_domains = [d.strip().lower().lstrip('@') for d in internal_domains.split(',') if d.strip()]
    detector = options["detector"]
    checksum = options.get('checksum', True)
    key = (text, detector, checksum)
    if cache is None:
        raw = _raw_matches(text, detector, checksum)
    else:
        if key not in cache:
            cache[key] = _raw_matches(text, detector, checksum)
        raw = cache[key]
    result = []
    for hit in raw:
        value = text[hit["start"]:hit["end"]]
        if detector in {'PHONE', 'RU_SNILS', 'RU_PASSPORT', 'INN'}:
            form = 'compact' if value.isdigit() or value.lstrip('+').isdigit() else 'separated'
            if form not in options['formats']:
                continue
        if options.get('required_context'):
            window = options['context_window']
            local = text[max(0, hit['start'] - window):hit['end'] + window].casefold()
            if not any(p.casefold() in local for p in options['required_context']):
                continue
        if detector == "INN" and len(value) not in options["inn_lengths"]:
            continue
        if detector == "RU_SNILS" and options["confirmed_only"] and not hit.get("checksum_valid"):
            continue
        if detector == "PHONE" and not value.startswith(tuple(options["phone_prefixes"])):
            continue
        if detector == "EMAIL":
            domain = value.rsplit("@", 1)[-1].lower()
            internal = _domain_matches(domain, internal_domains)
            if options['email_scope'] == 'internal' and not internal or options['email_scope'] == 'external' and internal:
                continue
            allowed = options["email_domains"]
            if (allowed and not _domain_matches(domain, allowed)) or _domain_matches(domain, options["exclude_domains"]):
                continue
        if options["exclude_phrases"]:
            from app.text_match import excluded
            if excluded(text, hit["start"], hit["end"], options["exclude_phrases"]):
                continue
        result.append(dict(hit))
    return result
