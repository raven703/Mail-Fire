"""Conservative, offset-preserving obfuscation recovery (no morphology)."""
import re
import unicodedata
from functools import lru_cache

ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff]")
TOKEN = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{3,}")
CYRILLIC = re.compile("[А-Яа-яЁё]")
CONFUSABLES = str.maketrans({
    "a": "а", "c": "с", "e": "е", "o": "о", "p": "р",
    "x": "х", "y": "у", "k": "к", "m": "м", "t": "т",
    "A": "А", "C": "С", "E": "Е", "O": "О", "P": "Р",
    "X": "Х", "Y": "У", "K": "К", "M": "М", "T": "Т",
    "H": "Н", "h": "н", "B": "В", "b": "б",
})
DIGITS = str.maketrans({"0": "о", "3": "з", "4": "ч", "6": "б"})
SEPARATED = re.compile(r"(?<!\w)(?:[А-Яа-яЁё]\s*[.·_\-]\s*){2,}[А-Яа-яЁё](?!\w)")
# Protect structured technical fields, not every word containing one digit.
PROTECTED = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>]+|"
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[\w-]+|"
    r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|"
    r"\b(?![А-Яа-яЁё](?:_[А-Яа-яЁё]){2,}\b)[\w]+(?:[_/\\][\w]+)+\b|"
    r"\b(?:[A-ZА-Я]+-?\d{2,}[\w-]*|\d{2,}-?[A-ZА-Я][\w-]*)\b|"
    r"\x60[^\x60\n]+\x60"
)
VERSION = "mice-normalizer-v2"
DEFAULTS = {"enabled": False, "mode": "detect", "sensitivity": "medium",
            "apply_keywords": True, "apply_neural": False,
            "rut5_enabled": False, "rut5_scope": "selective"}


def configuration(value=None):
    return {**DEFAULTS, **(value or {})}


@lru_cache(maxsize=4096)
def restore_word(word):
    if not CYRILLIC.search(word) or sum(c.isdigit() for c in word) > 1:
        return word
    candidate = word.translate(CONFUSABLES).translate(DIGITS)
    # Latin B can represent a visually similar В or a transliterated Б.
    # A dictionary is used only to disambiguate spelling, never to lemmatize.
    if "B" in word and not re.search("[A-Za-z]", candidate):
        alternative = "".join("Б" if src == "B" else dst for src, dst in zip(word, candidate))
        if alternative != candidate:
            from app.text_match import _morph
            known = _morph().word_is_known
            if known(alternative.lower()) and not known(candidate.lower()):
                candidate = alternative
    return candidate


def normalized_variant(text, sensitivity="medium"):
    """Return recovered text, original source ranges, and transformation IDs."""
    if sensitivity not in {"low", "medium", "high"}:
        raise ValueError("Unknown sensitivity")
    spans, chars, changes = [], [], []
    def mark(name):
        if name not in changes:
            changes.append(name)

    protected = iter(PROTECTED.finditer(text))
    current = next(protected, None)
    for match in re.finditer(r".[\u0300-\u036f]*", text, re.DOTALL):
        while current and current.end() <= match.start():
            current = next(protected, None)
        locked = bool(current and current.start() < match.end())
        original = match.group()
        value = original if locked else unicodedata.normalize("NFKC", original)
        if value != original:
            mark("unicode_nfkc")
        for char in value:
            if not locked and ZERO_WIDTH.fullmatch(char):
                mark("invisible_characters")
                continue
            chars.append(char)
            spans.append((match.start(), match.end()))
    variant = "".join(chars)
    protected_ranges = [(m.start(), m.end()) for m in PROTECTED.finditer(variant)]
    def protected_at(start, end):
        # bisect on sorted nonoverlapping ranges; no per-token full scan.
        from bisect import bisect_right
        i = bisect_right(protected_ends, start)
        return i < len(protected_ranges) and protected_ranges[i][0] < end
    protected_ends = [b for _, b in protected_ranges]
    if sensitivity in {"medium", "high"}:
        def restore(match):
            return match.group() if protected_at(*match.span()) else restore_word(match.group())
        cleaned = TOKEN.sub(restore, variant)
        if cleaned != variant:
            mark("mixed_script_or_digits")
        variant = cleaned
    if sensitivity == "high":
        removed = set()
        for match in SEPARATED.finditer(variant):
            if not protected_at(*match.span()):
                removed.update(i for i in range(*match.span()) if re.match(r"[.·_\-\s]", variant[i]))
        if removed:
            mark("separated_letters")
            spans = [span for i, span in enumerate(spans) if i not in removed]
            variant = "".join(c for i, c in enumerate(variant) if i not in removed)
    return variant, spans, changes


def normalize(text, sensitivity="medium"):
    value, _, changes = normalized_variant(text, sensitivity)
    return value, changes
