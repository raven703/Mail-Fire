"""Bounded local mail-only parsing; no server imports or attachment extraction to disk."""
import hashlib
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

from app.ml import group_hash


class MailImportError(ValueError):
    pass


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in ("br", "p", "div", "tr", "li") and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_html(value):
    parser = PlainHTML()
    parser.feed(value)
    return "".join(parser.parts)


# Same encoded message/rfc822 handling as app.mail._MailPart, without importing
# app.config, BeautifulSoup or the server environment.
class MailPart(EmailMessage):
    def get_content_maintype(self):
        if self.get_content_type() == "message/rfc822" and self.get(
                "Content-Transfer-Encoding", "").strip().lower() in ("base64", "quoted-printable"):
            return "application"
        return super().get_content_maintype()


class MailReader:
    def __init__(self, *, max_depth=5, max_messages=100, max_file_bytes=20 * 1024 * 1024,
                 max_extracted_bytes=50 * 1024 * 1024, max_total_bytes=256 * 1024 * 1024):
        values = (max_depth, max_messages, max_file_bytes, max_extracted_bytes, max_total_bytes)
        if any(type(v) is not int or v < 1 for v in values):
            raise MailImportError("Mail limits must be positive integers")
        self.max_depth, self.max_messages = max_depth, max_messages
        self.max_file_bytes, self.max_extracted_bytes = max_file_bytes, max_extracted_bytes
        self.max_total_bytes = max_total_bytes
        self.stats = {"formats": {"eml": 0, "msg": 0}, "nested_messages": 0, "errors": 0}
        self.total = 0
        self.attachment_count = 0
        self.issues = []

    def issue(self, reason, location="0"):
        self.issues.append({"location": location, "reason": str(reason)})

    def recover(self, callback, location):
        try:
            callback()
        except Exception as exc:
            self.issue(f"{type(exc).__name__}: {exc}", location)

    def charge(self, size):
        self.extracted += size
        self.total += size
        if self.extracted > self.max_extracted_bytes or self.total > self.max_total_bytes:
            raise MailImportError("Extracted data byte limit exceeded")

    def check_node(self, depth):
        if depth > self.max_depth:
            raise MailImportError("Nested mail depth limit exceeded")
        if self.count >= self.max_messages:
            raise MailImportError("Mail message count limit exceeded")

    def read(self, path, preliminary, labels):
        self.count, self.extracted = 0, 0
        self.attachment_count = 0
        self.rows, self.issues = [], []
        try:
            if path.is_symlink() or not path.is_file() or any(p.is_symlink() for p in path.parents):
                raise MailImportError("Mail input must be a regular file without symlink parents")
            with path.open("rb") as stream:
                raw = stream.read(self.max_file_bytes + 1)
            if len(raw) > self.max_file_bytes:
                raise MailImportError("Mail file byte limit exceeded")
            self.source = {"file": str(path.resolve()), "sha256": hashlib.sha256(raw).hexdigest(),
                           "preliminary_label": preliminary}
            if path.suffix.lower() == ".eml":
                self.source["eml"] = str(path.resolve())  # legacy local provenance
            self.parse(raw, path.suffix.lower()[1:], 0, None, "0", labels)
        except Exception as exc:
            self.issue(f"{type(exc).__name__}: {exc}")
        self.status = "partial" if self.rows and self.issues else "ok" if self.rows else "failed"
        self.stats["errors"] += int(bool(self.issues))
        for row in self.rows:
            row["parse_status"] = self.status
            for source in row["sources"]:
                source["parse_status"] = self.status
            if self.status != "ok":
                row["annotation_status"] = "pending"
        result, self.rows = self.rows, []
        return result

    def add(self, subject, body, fmt, depth, parent, location, labels, thread=""):
        from app.semantic_text import prepare
        body = prepare(body)
        subject = prepare(subject)
        text = (subject.strip() + "\n" + body.strip()).strip()
        if not text:
            raise MailImportError("Empty mail subject and body")
        self.charge(len(text.encode("utf-8")))
        ident = group_hash(text)
        if depth == 0:
            self.root = ident
            self.group = hashlib.sha256(thread.encode()).hexdigest() if thread else ident
        source = dict(self.source, format=fmt, depth=depth, parent_id=parent,
                      root_id=self.root, location=location, text_origin="own_subject_and_body")
        row = dict(id=ident, group_id=self.group, text=text, subject=subject, body=body,
                   labels=sorted(set(labels or [])), sources=[source])
        from app.semantic_text import VERSION
        row['text_preparation_version'] = VERSION
        row['text_preparation'] = {**body.stats, 'text_sha256': hashlib.sha256(text.encode()).hexdigest()}
        if labels is None:
            row["annotation_status"] = "pending"
        self.rows.append(row)
        self.count += 1
        self.stats["formats"][fmt] += 1
        self.stats["nested_messages"] += int(depth > 0)
        return ident

    def parse(self, raw, fmt, depth, parent, location, labels):
        self.check_node(depth)
        if len(raw) > self.max_file_bytes:
            raise MailImportError("Nested mail file byte limit exceeded")
        self.charge(len(raw))
        if fmt == "eml":
            self.eml(raw, depth, parent, location, labels)
        elif fmt == "msg":
            import extract_msg

            def attachment_factory(msg, directory):
                from extract_msg.attachments import initStandardAttachment

                self.attachment_count += 1
                if self.attachment_count > self.max_messages * 20:
                    raise MailImportError("Outlook attachment count limit exceeded")
                return initStandardAttachment(msg, directory)

            with extract_msg.openMsg(raw, delayAttachments=True, initAttachment=attachment_factory) as msg:
                self.msg(msg, depth, parent, location, labels)
        else:
            raise MailImportError("Expected EML or MSG extension")

    def eml(self, raw, depth, parent, location, labels):
        message = BytesParser(_class=MailPart, policy=policy.default).parsebytes(raw)
        if not any(message.get(k) for k in ("From", "To", "Subject", "Message-ID")):
            raise MailImportError("Unrecognized EML headers")
        # Walk MIME structure iteratively and never descend into attached messages.
        stack, children, plain, html = [(message, location)], [], [], []
        parts = 0
        while stack:
            part, loc = stack.pop()
            parts += 1
            if parts > self.max_messages * 20:
                raise MailImportError("MIME part count limit exceeded")
            if part.defects:
                self.issue(f"Malformed MIME: {part.defects}", loc)
            mime = part.get_content_type()
            suffix = Path(part.get_filename() or "").suffix.lower()
            if mime == "message/rfc822":
                if part.is_multipart():
                    payloads = [p.as_bytes(policy=policy.SMTP) for p in part.get_payload()]
                else:
                    payloads = [part.get_payload(decode=True) or b""]
                children.extend((p, "eml", f"{loc}.{i}") for i, p in enumerate(payloads))
            elif suffix in (".eml", ".msg"):
                children.append((part.get_payload(decode=True) or b"", suffix[1:], loc))
            elif part.is_multipart():
                stack.extend((p, f"{loc}.{i}") for i, p in reversed(list(enumerate(part.get_payload()))))
            elif not part.get_filename() and part.get_content_disposition() != "attachment" and mime in ("text/plain", "text/html"):
                try:
                    value = part.get_content()
                except (LookupError, UnicodeError, ValueError) as exc:
                    self.issue(f"Text decoding fallback: {type(exc).__name__}", loc)
                    value = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
                self.charge(len(value.encode("utf-8")))
                (plain if mime == "text/plain" else html).append(value)
                if part.defects:
                    self.issue(f"Malformed MIME payload: {part.defects}", loc)
            elif mime.startswith("multipart/") and not part.is_multipart():
                payload = part.get_payload(decode=True) or b""
                if payload:
                    self.charge(len(payload))
                    plain.append(payload.decode("utf-8", errors="replace"))
                    self.issue("Recovered undecodable multipart payload as text", loc)
        refs = str(message.get("References", "")).split()
        thread = refs[0] if refs else str(message.get("In-Reply-To", "") or message.get("Message-ID", ""))
        # Use the same extracted representation and MIME deduplication contract
        # as production; never prefer plain text and discard unique HTML prose.
        from app.semantic_text import body_representations, prepare
        extracted, representations = body_representations(raw)
        body = prepare(extracted, representations=representations)
        ident = self.add(str(message.get("Subject", "")), body,
                         "eml", depth, parent, location, labels, thread)
        for raw_child, fmt, loc in children:
            self.recover(lambda: self.parse(raw_child, fmt, depth + 1, ident, loc, None), loc)

    def msg(self, msg, depth, parent, location, labels):
        self.check_node(depth)
        body = msg.body or ""
        if not body and msg.htmlBody:
            html = msg.htmlBody
            if isinstance(html, bytes):
                # HTML declares its own charset in many Outlook messages.
                from bs4 import UnicodeDammit

                html = UnicodeDammit(html, is_html=True).unicode_markup
                if html is None:
                    raise MailImportError("Cannot decode Outlook HTML")
            self.charge(len(html.encode("utf-8")))
            body = plain_html(html)
        ident = self.add(msg.subject or "", body, "msg", depth, parent, location, labels,
                         getattr(msg, "messageId", "") or "")
        # delayAttachments propagates to embedded MSG objects, bounding recursion
        # before their own attachments are initialized by extract-msg.
        attachments = msg.attachments
        if len(attachments) > self.max_messages * 20:
            raise MailImportError("Outlook attachment count limit exceeded")
        from extract_msg.enums import AttachmentType

        for i, att in enumerate(attachments):
            loc = f"{location}.{i}"
            def child():
                if att.type == AttachmentType.MSG:
                    self.check_node(depth + 1)
                    self.msg(att.data, depth + 1, ident, loc, None)
                else:
                    suffix = Path(att.longFilename or att.shortFilename or "").suffix.lower()
                    if suffix in (".eml", ".msg"):
                        self.check_node(depth + 1)
                        data = att.data
                        if not isinstance(data, bytes):
                            raise MailImportError("Unsupported Outlook message attachment")
                        self.parse(data, suffix[1:], depth + 1, ident, loc, None)
            self.recover(child, loc)