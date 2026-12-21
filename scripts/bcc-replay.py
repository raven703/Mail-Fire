#!/usr/bin/env python3
"""Replay EML copies to the trusted MICE BCC SMTP collector (Python 3.8+)."""
import argparse
import email.policy
import math
import random
import re
import smtplib
import ssl
import sys
import time
import uuid
from datetime import datetime
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from pathlib import Path


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def address(value):
    # Envelope addresses only; display names and header injection are not valid.
    return bool(re.fullmatch(r"[^\s<>@\x00-\x1f]+@[^\s<>@\x00-\x1f]+", value, re.ASCII)
                and value.isascii())


def prepare_message(raw, unique=False):
    if not raw.strip():
        raise ValueError("empty EML")
    header = BytesHeaderParser(policy=email.policy.default).parsebytes(raw)
    sender = ""
    if str(header.get("Return-Path", "")).strip() != "<>":
        candidates = getaddresses([str(header.get("Return-Path", "")),
                                   str(header.get("From", ""))])
        sender = next((a for _, a in candidates if address(a)), "")
    # SMTP DATA uses CRLF. Do not reserialize MIME, attachments or original headers.
    wire = re.sub(rb"\r?\n", b"\r\n", raw)
    if unique:
        wire = b"X-MICE-Replay-ID: " + uuid.uuid4().hex.encode("ascii") + b"\r\n" + wire
    return sender, wire


def log(text):
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


def deliver(args, sender, wire):
    """Retry explicit transient SMTP refusals; never retry an uncertain DATA delivery."""
    for attempt in range(args.retries + 1):
        conn = None
        try:
            conn = smtplib.SMTP(args.host, args.port, timeout=args.timeout,
                               local_hostname="replay.mice.invalid")
            conn.ehlo_or_helo_if_needed()
            if args.starttls:
                context = ssl.create_default_context(cafile=args.ca_file)
                conn.starttls(context=context)
                conn.ehlo()
            conn.sendmail(sender, [args.recipient], wire)
            return "OK", "250 accepted"
        except smtplib.SMTPRecipientsRefused as exc:
            code, msg = next(iter(exc.recipients.values()))
        except smtplib.SMTPResponseException as exc:
            code, msg = exc.smtp_code, exc.smtp_error
        except (OSError, smtplib.SMTPServerDisconnected) as exc:
            # At/after DATA the server may already have stored the mail.
            return ("UNKNOWN" if conn is not None else "ERROR"), str(exc)
        except smtplib.SMTPException as exc:
            return "ERROR", str(exc)
        finally:
            if conn is not None:
                # A failed QUIT must not change an already accepted delivery.
                try:
                    conn.quit()
                except (OSError, smtplib.SMTPException):
                    pass
                finally:
                    conn.close()
        if isinstance(msg, bytes):
            msg = msg.decode("utf-8", errors="replace")
        detail = f"{code} {msg}"
        if code in (530, 535) or (code == 550 and "source not allowed" in msg.lower()):
            return "STOP", detail
        if not (400 <= code < 500) or attempt >= args.retries:
            return "ERROR", detail
        delay = min(60, 5 * 2 ** attempt)
        log(f"Temporary refusal: {detail}; retry in {delay}s")
        time.sleep(delay)


def file_identity(path):
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def remove_sent(path, identity):
    # Avoid deleting a replacement file that arrived while SMTP was processing.
    try:
        if file_identity(path) != identity:
            return "source file changed; retained"
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return str(exc)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="directory with .eml files (recursive)")
    parser.add_argument("--host", default="127.0.0.1", help="MICE SMTP host")
    parser.add_argument("--port", type=int, default=12525, help="MICE published SMTP port")
    parser.add_argument("--recipient", default="bcc@mice.invalid", help="BCC envelope recipient")
    parser.add_argument("--rate", type=positive, default=300, help="average messages/hour (default 300)")
    parser.add_argument("--limit", type=int, help="maximum number of files")
    parser.add_argument("--unique", action="store_true", help="add a unique replay header to bypass raw EML deduplication")
    parser.add_argument("--keep-sent", action="store_true", help="keep accepted EML files (default: delete only after SMTP success)")
    parser.add_argument("--ordered", action="store_true", help="send in filename order instead of random order")
    parser.add_argument("--dry-run", action="store_true", help="inspect files without SMTP or delays")
    parser.add_argument("--starttls", action="store_true", help="require verified STARTTLS")
    parser.add_argument("--ca-file", help="custom CA certificate for STARTTLS")
    parser.add_argument("--timeout", type=positive, default=60, help="SMTP timeout seconds")
    parser.add_argument("--retries", type=int, default=3, help="retries for explicit 4xx responses")
    args = parser.parse_args()
    if not args.folder.is_dir():
        parser.error("folder does not exist")
    if not 1 <= args.port <= 65535 or not address(args.recipient):
        parser.error("invalid SMTP port or BCC envelope address")
    if args.retries < 0 or (args.limit is not None and args.limit <= 0):
        parser.error("invalid retries or limit")
    if args.ca_file and not args.starttls:
        parser.error("--ca-file requires --starttls")

    files = sorted(p for p in args.folder.rglob("*")
                   if p.is_file() and p.suffix.lower() == ".eml")
    if not args.ordered:
        random.shuffle(files)
    if args.limit is not None:
        files = files[:args.limit]
    if not files:
        parser.error("no .eml files found")

    log(f"Files: {len(files)} | SMTP: {args.host}:{args.port} | "
        f"Rate: {args.rate:g}/h | Unique: {args.unique} | Dry run: {args.dry_run} | "
        f"Delete accepted files: {not args.keep_sent and not args.dry_run}")
    counts = {"OK": 0, "ERROR": 0, "UNKNOWN": 0, "DRY": 0, "STOP": 0, "CLEANUP": 0}
    started = time.monotonic()
    interrupted = False
    try:
        for index, file in enumerate(files, 1):
            sent_at = time.monotonic()
            try:
                identity = file_identity(file)
                sender, wire = prepare_message(file.read_bytes(), args.unique)
                if file_identity(file) != identity:
                    raise ValueError("source changed while reading; retained")
                if args.dry_run:
                    state, detail = "DRY", f"{len(wire)} bytes; envelope from {sender or '<>'}"
                else:
                    state, detail = deliver(args, sender, wire)
                    if state == "OK" and not args.keep_sent:
                        cleanup_error = remove_sent(file, identity)
                        if cleanup_error:
                            state, detail = "CLEANUP", f"SMTP accepted; source retained: {cleanup_error}"
                        else:
                            detail += "; file removed"
            except (OSError, ValueError) as exc:
                state, detail = "ERROR", str(exc)
            counts[state] += 1
            log(f"[{index}/{len(files)}] {state} {file.relative_to(args.folder)} | {detail}")
            if state == "STOP":
                break
            if index < len(files) and not args.dry_run:
                # Poisson arrivals. SMTP time counts towards the interval;
                # no catch-up burst after a slow delivery or retry.
                interval = random.expovariate(args.rate / 3600)
                time.sleep(max(0, interval - (time.monotonic() - sent_at)))
    except KeyboardInterrupt:
        interrupted = True
        log("Interrupted by operator")
    finally:
        elapsed = time.monotonic() - started
        log(f"Summary: {counts}; {elapsed:.1f}s; "
            f"remaining={len(files) - sum(counts.values())}")
    if interrupted:
        return 130
    return 1 if counts["ERROR"] or counts["UNKNOWN"] or counts["STOP"] or counts["CLEANUP"] else 0


if __name__ == "__main__":
    sys.exit(main())
