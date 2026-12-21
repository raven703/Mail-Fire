"""List search syntax. Keep the existing positive query intact."""
import re

_NEGATIVE = re.compile(r'(?<!\S)-\s*(?:"([^"]+)"|([^\s"-][^\s]*))')


def split_search(value):
    excluded = []

    def remove(match):
        term = (match[1] or match[2]).strip()
        if term and term not in excluded:
            excluded.append(term)
        return ""

    return _NEGATIVE.sub(remove, value).strip(), excluded


def address_pattern(term):
    """Match only complete addresses or exact domains in sender / JSON recipients."""
    if not re.fullmatch(r"(?:[^\s@]+@)?[\w-]+(?:\.[\w-]+)+", term):
        return None
    prefix = r'(^|[<"\s,])' if "@" in term else "@"
    return prefix + re.escape(term) + r'($|[>"\s,])'


def search_conditions(query):
    positive, excluded = split_search(query)
    if positive:
        yield False, positive, None
    for term in excluded:
        yield True, term, address_pattern(term)
