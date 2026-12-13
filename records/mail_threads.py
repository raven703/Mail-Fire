"""Pure conversation matching, independent of analysis and persistence."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parsedate_to_datetime
import re
import unicodedata

PREFIX = re.compile(r"^\s*(?:re|fw|fwd|aw|wg|ответ|пересылка|пер)\s*:\s*", re.I)
MSGID = re.compile(r"<([^<>\s]+@[^<>\s]+)>")
WINDOW = timedelta(days=14)
MAX_HEADER = 65536
MAX_IDS = 100


def header(headers, name):
    if not isinstance(headers, dict):
        return ""
    values = []
    for key, value in headers.items():
        if str(key).casefold() == name:
            values.extend(value if isinstance(value, (list, tuple)) else [value])
    return " ".join(v[:MAX_HEADER] for v in values[:MAX_IDS] if isinstance(v, str))[:MAX_HEADER]


def normalize_subject(subject):
    subject = unicodedata.normalize("NFKC", subject or "")
    while PREFIX.match(subject):
        subject = PREFIX.sub("", subject, count=1)
    return " ".join(subject.casefold().split())


def message_ids(value):
    return frozenset(local + "@" + domain.casefold()
                     for token in MSGID.findall(value[:MAX_HEADER])[:MAX_IDS]
                     for local, domain in [token.rsplit("@", 1)])


def sent_at(headers):
    try:
        stamp = parsedate_to_datetime(header(headers, "date"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError, AttributeError):
        return None


@dataclass(frozen=True)
class ThreadMail:
    key: str
    subject: str
    participants: frozenset
    own_ids: frozenset
    parent_ids: frozenset
    sent: datetime | None
    reply: bool

    @classmethod
    def from_message(cls, message):
        headers = message.headers
        subject = message.subject or ""
        raw = [message.sender or ""] + [a for a in (message.recipients or []) if isinstance(a, str)]
        addresses = frozenset(a.casefold() for _, a in getaddresses(raw) if a.count("@") == 1)
        own = message_ids(header(headers, "message-id"))
        parents = message_ids(header(headers, "in-reply-to") + " " + header(headers, "references"))
        return cls(str(message.pk), normalize_subject(subject), addresses, own,
                   parents - own, sent_at(headers), bool(PREFIX.match(subject)))


def group_messages(messages):
    """Deterministic grouping with conservative fallback for headerless replies."""
    rows = sorted(messages, key=lambda row: row.key)
    parent = {row.key: row.key for row in rows}
    explicit = set()
    tokens = {}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def join(left, right):
        a, b = sorted((root(left), root(right)))
        parent[b] = a

    owners = {}
    for row in rows:
        for token in row.own_ids:
            owners.setdefault(token, set()).add(row.key)
    # Conflicting Message-IDs are not evidence of a conversation. In particular,
    # never merge unrelated imports just because their software reused an ID.
    conflicts = {token for token, keys in owners.items() if len(keys) > 1}
    for row in rows:
        for token in sorted((row.own_ids | row.parent_ids) - conflicts):
            if token in tokens:
                other = tokens[token]
                join(row.key, other)
                explicit.update((row.key, other))
            else:
                tokens[token] = row.key

    candidates = {}
    chronological = sorted((row for row in rows if row.sent is not None),
                           key=lambda row: (row.sent, row.key))
    for row in chronological:
        if not row.subject or len(row.participants) < 2:
            continue
        signature = (row.subject, row.participants)
        previous = candidates.setdefault(signature, [])
        previous[:] = [old for old in previous if row.sent - old.sent <= WINDOW]
        if row.reply and not row.parent_ids and not row.own_ids.intersection(conflicts) and row.key not in explicit:
            possible = {root(old.key) for old in previous if old.sent < row.sent}
            if len(possible) == 1:
                join(row.key, possible.pop())
        previous.append(row)

    groups = {}
    for row in rows:
        groups.setdefault(root(row.key), []).append(row.key)
    return [(tuple(keys), "headers" if any(k in explicit for k in keys)
             else "heuristic" if len(keys) > 1 else "single")
            for _, keys in sorted(groups.items())]
