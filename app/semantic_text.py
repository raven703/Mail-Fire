"""Canonical semantic-input preparation, shared verbatim with MICE Trainer.

No network, ML, anonymisation, spelling recovery or source mutation. Coordinates
are Python Unicode offsets. Only literal, contiguous source spans may be mapped.
"""
import hashlib
import html
import re
from time import monotonic

VERSION = "mice-semantic-text-v1"
URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+")
HTML = re.compile(r"</?(?:html|head|body|script|style|title|meta|link|div|p|br|a|span|table|tr|td|th|ul|ol|li|img|blockquote|section|article|font|strong|b|i|em|pre|code|h[1-6])(?:\s[^<>]*?)?\s*/?>", re.I)
HIDDEN = re.compile(r"<(script|style|head)\b[^>]*>.*?</\1\s*>|<!--[\s\S]*?-->", re.I | re.S)
ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")


def compatible(version):
    """Legacy metadata stays readable, but is never claimed to be prepared."""
    if version not in (None, VERSION):
        raise ValueError(f"Incompatible text preparation: {version}; expected {VERSION}")


class PreparedText(str):
    """An explicit in-process marker prevents cleaning twice, including slices."""

    def __new__(cls, value, source=None, offsets=None, stats=None):
        instance = super().__new__(cls, value)
        instance.source = value if source is None else source
        instance.offsets = tuple((i, i + 1) for i in range(len(value))) if offsets is None else tuple(offsets)
        instance.stats = stats or {}
        return instance

    def __getitem__(self, key):
        value = super().__getitem__(key)
        if isinstance(key, slice):
            return PreparedText(value, self.source, self.offsets[key], self.stats)
        return value

    def strip(self, chars=None):
        left = len(self) - len(str(self).lstrip(chars))
        right = len(str(self).rstrip(chars))
        return self[left:max(left, right)]

    def __reduce__(self):
        return (PreparedText, (str(self), self.source, self.offsets, self.stats))

    def original_span(self, start, end):
        if not (type(start) is int and type(end) is int and 0 <= start < end <= len(self)):
            return None
        points = self.offsets[start:end]
        if any(point is None for point in points):
            return None
        a, b = points[0][0], points[-1][1]
        if any(x[1] != y[0] for x, y in zip(points, points[1:])) or self.source[a:b] != self[start:end]:
            return None
        return {"start": a, "end": b, "text": self.source[a:b]}

    def __deepcopy__(self, memo):
        return self

    def mapped_spans(self, spans):
        return [mapped for span in spans if (mapped := self.original_span(span.get("start"), span.get("end"))) is not None]


def prepare(value, *, representations=()):
    """Prepare a source once; deduplicate only explicit alternate body views.

    Never deduplicate arbitrary repeated paragraphs: quotations and forwarded
    messages are evidence. MIME representations must address exact source text.
    """
    if isinstance(value, PreparedText):
        return value
    if not isinstance(value, str):
        raise TypeError("Semantic input must be text")
    tick = monotonic()
    text = value
    offsets = [(i, i + 1) for i in range(len(value))]
    counts = dict(removed_urls=0, removed_technical_elements=0, excluded_duplicates=0)

    def replace(pattern, callback, counter=None):
        nonlocal text, offsets
        pieces, positions, cursor = [], [], 0
        for match in pattern.finditer(text):
            replacement = callback(match)
            pieces.extend((text[cursor:match.start()], replacement))
            positions.extend(offsets[cursor:match.start()])
            # A changed/entity-decoded character is deliberately not asserted
            # to be the same literal as an original HTML byte sequence.
            positions.extend(offsets[match.start():match.end()] if replacement == match.group()
                             else [None] * len(replacement))
            cursor = match.end()
            if counter:
                counts[counter] += 1
        pieces.append(text[cursor:])
        positions.extend(offsets[cursor:])
        text, offsets = "".join(pieces), positions

    # Remove proven duplicate alternate views, not arbitrary matching lines.
    seen, removals = set(), []
    previous_end = 0
    for row in representations:
        a, b = row.get("start"), row.get("end")
        if type(a) is not int or type(b) is not int or not previous_end <= a <= b <= len(value):
            raise ValueError("Invalid body representation boundary")
        previous_end = b
        candidate = prepare(value[a:b])
        key = " ".join(candidate.split())
        if key and key in seen:
            removals.append((a, b))
            counts["excluded_duplicates"] += 1
        seen.add(key)
    for a, b in reversed(removals):
        text, offsets = text[:a] + text[b:], offsets[:a] + offsets[b:]

    # Tags are removed before entities are decoded: &lt;...&gt; in prose is
    # literal content, not a second opportunity to interpret markup.
    replace(HIDDEN, lambda m: "\n", "removed_technical_elements")
    replace(HTML, lambda m: "\n" if re.match(r"</?(?:p|div|br|tr|li|blockquote|h[1-6])\b", m.group(), re.I) else " ", "removed_technical_elements")
    replace(ENTITY, lambda m: html.unescape(m.group()))
    # Punctuation closing a prose URL is not part of the URL. Keep it.
    replace(URL, lambda m: m.group()[len(m.group().rstrip(".,;!?)\u3002")):], "removed_urls")
    replace(re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufeff]"), lambda m: "", "removed_technical_elements")
    replace(re.compile(r"\r\n?"), lambda m: "\n")
    replace(re.compile(r"[^\S\n]+"), lambda m: " ")
    replace(re.compile(r" *\n *"), lambda m: "\n")
    replace(re.compile(r"\n{3,}"), lambda m: "\n\n")
    result = PreparedText(text, value, offsets).strip()
    result.stats = {"version": VERSION, "original_chars": len(value), "prepared_chars": len(result),
                    **counts, "duration_ms": round((monotonic() - tick) * 1000, 3),
                    "text_sha256": hashlib.sha256(result.encode()).hexdigest()}
    return result


def prepare_row(row):
    """Dataset creation only, before annotation. Never rewrite a BIO dataset."""
    version = row.get("text_preparation_version")
    compatible(version)
    if version:
        expected = row.get('text_preparation', {}).get('text_sha256')
        if expected and expected != hashlib.sha256(row['text'].encode()).hexdigest():
            raise ValueError('Prepared dataset text hash mismatch')
        return dict(row)
    if row.get("threat_spans") or row.get("span_annotation_status") in {"complete", "partial"}:
        raise ValueError("Annotated input cannot be prepared; create a new unannotated dataset first")
    value = row.get("text", (row.get("subject", "") + "\n" + row.get("body", "")).strip())
    result = prepare(value, representations=row.get("body_representations", ()))
    return {**row, "text": str(result), "text_preparation_version": VERSION,
            "text_preparation": result.stats}


def dataset_version(rows):
    versions = {row.get("text_preparation_version") for row in rows}
    for version in versions:
        compatible(version)
    for row in rows:
        expected = row.get('text_preparation', {}).get('text_sha256')
        if expected and expected != hashlib.sha256(row['text'].encode()).hexdigest():
            raise ValueError('Prepared dataset text hash mismatch')
    if len(versions) != 1:
        raise ValueError("Mixed text preparation versions in dataset")
    return next(iter(versions))


def dataset_text(row):
    """Use a prepared dataset verbatim, including during held-out evaluation."""
    compatible(row.get('text_preparation_version'))
    if row.get('text_preparation_version'):
        return PreparedText(row['text'], stats=row.get('text_preparation') or {'version': VERSION})
    return row['text']


def body_representations(raw):
    """Recover MIME view boundaries for legacy stored extractions, locally.

    Only return boundaries when the entire reconstructed body matches exactly.
    Never guess boundaries in OCR, forwarded messages or arbitrary paragraphs.
    """
    from email import policy
    from email.parser import BytesParser

    if not raw or raw.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        return '', []
    message = BytesParser(policy=policy.default).parsebytes(raw)
    texts, rows, stack = [], [], [message]
    while stack:
        part = stack.pop()
        mime = part.get_content_type()
        if mime == 'message/rfc822':
            continue
        if part.is_multipart():
            stack.extend(reversed(part.get_payload()))
        elif not part.get_filename() and part.get_content_maintype() == 'text':
            value = (part.get_payload(decode=True) or b'').decode(part.get_content_charset() or 'utf-8', errors='replace')
            if mime == 'text/html':
                # Only the parser image includes BeautifulSoup. In a lightweight
                # worker keep the stored text without guessing MIME offsets.
                try:
                    from bs4 import BeautifulSoup
                except ModuleNotFoundError as exc:
                    if exc.name != "bs4":
                        raise
                    return "", []
                value = BeautifulSoup(value, 'html.parser').get_text(' ')
            start = sum(map(len, texts)) + len(texts)
            rows.append({'start': start, 'end': start + len(value), 'mime': mime})
            texts.append(value)
    return '\n'.join(texts), rows