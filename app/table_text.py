"""Neural-only table projection. All spans address the original DLP text."""
import csv
import io
import re
from pathlib import PurePath

from app.semantic_text import PreparedText, prepare

TABLES = {'.xls', '.xlsx', '.ods', '.csv'}
SKIP = 'table_no_semantic_text'
NUMBER = re.compile(r'(?i)[+($€₽\s-]*\d[\d.,:/() +%№\s-]*(?:[eE][+-]?\d+|руб\.?|RUB|USD|EUR|₽|€|\$|г\.?|AM|PM)?')
DATE = re.compile(r'(?i)\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?')
SECRET = re.compile(r'(?i)\b(?:пароль|код доступа|пароль доступа|password|pin|токен|ключ)\s*[:=]?\s*$')
LABEL = re.compile(r'(?i)(инн|снилс|телефон|сч[её]т|тел\.)\s*:?\s*([+\d][\d ()-]+)')


def ods_cells(text, sheets):
    # The archive extractor retains the unmodified XML for DLP. Walk its
    # lexical tokens without resolving entities, links or repeated rows.
    paragraph = formula = False
    for token in re.finditer(r'<[^<>]*>|[^<>]+', text):
        part = token.group()
        if part.startswith('<table:table '):
            name = re.search(r"""table:name=["']([^"']+)""", part)
            if name:
                sheets.append(name[1])
        elif part.startswith('<table:table-cell'):
            formula = 'table:formula=' in part
        elif part.startswith('</table:table-cell'):
            formula = False
        elif part.startswith('<text:p'):
            paragraph = not part.endswith('/>')
        elif part.startswith('</text:p'):
            paragraph = False
        elif paragraph and not formula and not part.startswith('<'):
            yield token.span()


def cells(text, suffix, layout, sheets):
    if suffix == '.ods' and '<table:table' in text:
        yield from ods_cells(text, sheets)
        return
    if layout:
        start = 0
        for lengths in layout:
            for length in lengths:
                if start >= len(text):
                    return
                yield start, min(len(text), start + length)
                start += length + 1
        if start >= len(text):
            return
    else:
        start = 0
    sample = text[:8192]
    delimiter = next((d for d in ('\t', ';', ',') if d in sample), ',')
    for line in io.StringIO(text[start:]):
        if suffix == '.csv':
            try:
                values = next(csv.reader([line], delimiter=delimiter), [])
            except csv.Error:
                values = [line]
        else:
            values = line.split('\t')
        cursor = 0
        for value in values:
            raw = value.replace('"', '""') if suffix == '.csv' else value
            pos = line.find(raw, cursor)
            if pos >= 0:
                yield start + pos, start + pos + len(raw)
                cursor = pos + len(raw)
        start += len(line)


def project(text, filename, details=None, representations=()):
    suffix = PurePath(filename.lower()).suffix
    if suffix not in TABLES:
        return prepare(text, representations=representations)
    details = details or getattr(text, 'table_details', None) or {}
    seen, offsets, pieces = set(), [], []
    previous = None
    sheets = list(details.get('table_sheets', ()))
    for a, b in cells(text, suffix, details.get('table_layout'), sheets):
        value = text[a:b].strip()
        if not value:
            previous = None
            continue
        a += len(text[a:b]) - len(text[a:b].lstrip())
        b = a + len(value)
        secret = previous is not None and not text[previous:a].strip(' \t;",')
        previous = b if SECRET.search(value) else None
        if value.startswith(('=', 'of:=', '+=')):
            continue
        if not secret and (NUMBER.fullmatch(value) or DATE.fullmatch(value) or not any(c.isalpha() for c in value)):
            continue
        label = LABEL.fullmatch(value)
        if label:
            value = label[1]
            b = a + len(value)
        key = value.casefold()
        if key in seen and not secret and previous is None:
            continue
        seen.add(key)
        if pieces:
            pieces.append('\n' if '\n' in text[last:a] else ' ')
            offsets.append(None)
        pieces.append(value)
        offsets.extend((i, i + 1) for i in range(a, b))
        last = b
    for note in details.get('table_notes', ()):
        if note.casefold() in seen or not any(c.isalpha() for c in note):
            continue
        seen.add(note.casefold())
        pieces.append('\n' + note)
        offsets.extend([None] * (len(note) + 1))
    if pieces and sheets:
        prefix = ' | '.join(dict.fromkeys(sheets)) + '\n'
        pieces.insert(0, prefix)
        offsets[:0] = [None] * len(prefix)
    result = prepare(''.join(pieces))
    mapped = [offsets[p[0]] if p and p[1] == p[0] + 1 else None for p in result.offsets]
    return PreparedText(str(result), text, mapped, {**result.stats, 'original_chars': len(text),
                        'skip_reason': '' if result else SKIP})
