#!/usr/bin/env python3
"""MICE Test Lab: offline fixtures, safe SMTP delivery and read-only observation."""

import argparse
import fcntl
import hashlib
import json
import os
import random
import smtplib
import ssl
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEPARTMENTS = ("Руководство", "Бухгалтерия", "Финансы", "IT", "HR", "Безопасность", "Юридический", "Коммерческий", "Эксплуатация")
TOPICS = ("План работ", "Сверка счетов", "Бюджет отдела", "Обновление рабочих мест", "График собеседований", "Проверка пропусков", "Согласование договора", "План поставок", "Обслуживание здания")
DISTRIBUTION = {"business": 3500, "dlp": 750, "spam": 250, "technical": 250, "behavior": 250}
UNVERIFIED = (
    "UI: поиск, фильтры, аналитика, отчёты и серверные права доступа",
    "Повторный анализ: выполнить штатным действием и повторить collect",
    "ML/ONNX/ClamAV/Surya/visual/semantic: наличие задания не доказывает правильность вывода",
    "Доставка уведомлений внешним получателям (проверяется только сохранённый outbox)",
    "Многодневная UEBA: нужны изолированные временные тесты или реальное поступление по дням",
)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def organization():
    people = []
    for i in range(100):
        department = i % len(DEPARTMENTS)
        people.append({"id": i, "name": f"Тестов{i:03d} Синтетик Учебнович", "department": DEPARTMENTS[department],
                       "position": "Руководитель" if i < 9 else "Специалист", "manager": department if i >= 9 else None,
                       "email": f"employee{i:03d}@lab.invalid", "aliases": [f"alias{i:03d}@lab.invalid"],
                       "peers": [(i + 9) % 100, (i + 18) % 100], "external": f"partner{department}@contractor.invalid",
                       "behavior": ("steady", "external-sales", "large-documents", "service")[i % 4]})
    return {"employees": people, "mailboxes": [f"{name}@lab.invalid" for name in ("support", "accounts", "security", "noreply")],
            "external": [f"partner{i}@contractor.invalid" for i in range(9)]}


def smtp_bytes(message):
    # The email generator can leave LF-only lines inside base64 message/rfc822
    # parts. smtplib sends bytes verbatim, so canonicalize before hashing.
    data = message.as_bytes(policy=policy.SMTP).replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    if any(len(line) > 998 for line in data.split(b"\r\n")):
        raise ValueError("SMTP line exceeds 998 octets")
    return data


def generate(args):
    from attachments import KINDS, document

    snapshot = read(args.snapshot)
    if not snapshot.get("categories"):
        raise ValueError("Нужен снимок реальных категорий MICE")
    plan = read(args.plan)
    active = {row["id"] for row in snapshot["categories"] if row["active"]}
    for scenario in plan["dlp"]:
        if not scenario["categories"] or not set(scenario["categories"]) <= active:
            raise ValueError("Эталон ссылается на отсутствующую/неактивную категорию")
        if not scenario.get("text") or not isinstance(scenario.get("incident"), bool) or "policy_ids" not in scenario:
            raise ValueError("DLP: нужны text, categories, incident, policy_ids")
    policy_ids = {row["id"] for row in snapshot["policies"]}
    if any(not set(s["policy_ids"]) <= policy_ids for s in plan["dlp"]):
        raise ValueError("Неизвестная политика")
    if not plan["dlp"] or plan.get("snapshot_sha256") != digest(canonical(snapshot)):
        raise ValueError("План должен быть привязан к SHA256 снимка; не меняйте эталон после отправки")
    destination = Path(args.output)
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "eml").mkdir()
    write(destination / "snapshot.json", snapshot)
    write(destination / "plan.json", plan)
    org = organization()
    write(destination / "organization.json", org)
    rng = random.Random(args.seed)
    counts = DISTRIBUTION if args.count == 5000 else {"business": 35, "dlp": 7, "spam": 3, "technical": 3, "behavior": 2}
    scenarios = [name for name, count in counts.items() for _ in range(count)]
    rng.shuffle(scenarios)
    run = digest(canonical([args.seed, snapshot, plan, args.count]))[:16]
    rows = []
    base = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
    for i, scenario in enumerate(scenarios):
        thread = i // 5
        sender = org["employees"][(thread * 9) % 100]
        recipient = org["employees"][sender["peers"][0]]
        source, target = (sender, recipient) if i % 2 == 0 else (recipient, sender)
        to = target["email"]
        tags = [source["behavior"], "reply" if i % 5 else "thread-start"]
        text = f"{TOPICS[source['id'] % 9]}. Согласуем план и сроки. Учебная организация, проект {thread:04d}, действие {i:04d}."
        expected = {"categories": [], "incident": False, "policy_ids": []}
        if scenario == "dlp":
            selected = plan["dlp"][i % len(plan["dlp"])]
            text += "\n" + selected["text"]
            expected = {key: selected[key] for key in ("categories", "incident", "policy_ids")}
            to = source["external"]
        elif scenario == "spam":
            text += "\nБезопасная учебная имитация: проверьте заявку на https://training.invalid/verify (не настоящий вход)."
            tags += ["incoming-spam", "inert-phishing"]
        elif scenario == "behavior":
            mode = ("mass-mail", "new-external", "attachment-growth", "service-mailbox", "alias")[i % 5]
            tags.append(mode)
            if mode == "new-external":
                to = f"new{i}@contractor.invalid"
            if mode == "service-mailbox":
                to = org["mailboxes"][0]
        message = EmailMessage(policy=policy.SMTP)
        source_address = source["aliases"][0] if i % 11 == 0 else source["email"]
        if scenario == "spam":
            source_address = f"training{i}@spam.invalid"
        message["From"], message["To"] = source_address, to
        cc = [org["mailboxes"][1]] if i % 7 == 0 else []
        bcc = [org["mailboxes"][2]] if i % 13 == 0 else []
        if "mass-mail" in tags:
            message.replace_header("To", ", ".join(p["email"] for p in org["employees"][:20]))
        if cc:
            message["Cc"] = ", ".join(cc)
        # Bcc is intentionally absent from delivered MIME, as with a real BCC copy.
        identifier = f"{run}-{i:05d}"
        message["Message-ID"] = f"<{identifier}@lab.invalid>"
        message["Date"] = format_datetime(base + timedelta(minutes=i))
        message["Subject"] = ("Re: " if i % 5 else "") + f"{TOPICS[source['id'] % 9]} [LAB-{run}-{thread:04d}]"
        if i % 5:
            message["In-Reply-To"] = f"<{run}-{i - 1:05d}@lab.invalid>"
            message["References"] = " ".join(f"<{run}-{n:05d}@lab.invalid>" for n in range(thread * 5, i))
        message.set_content(text)
        if i % 4 == 0:
            message.add_alternative(f"<html><body><p>{text}</p></body></html>", subtype="html")
        features = ["mime", "thread", "bcc-copy"]
        # The pilot exercises every document type, not just its three technical rows.
        if i < 10 or i % 3 == 0 or scenario == "technical":
            kind = KINDS[i % len(KINDS)]
            name, mime, payload = document(kind, "SYNTHETIC DOCUMENT " + identifier + "\n" + text)
            message.add_attachment(payload, *mime.split("/"), filename=name)
            features.append(kind)
        if "attachment-growth" in tags:
            message.add_attachment((f"SYNTHETIC {identifier}\n" * 12000).encode(), "application", "octet-stream", filename="volume.txt")
        if i % 17 == 0:
            forwarded = EmailMessage(policy=policy.SMTP)
            forwarded["From"], forwarded["To"] = source_address, to
            forwarded["Subject"] = "Earlier synthetic discussion"
            forwarded.set_content("Согласован учебный план без конфиденциальных сведений.")
            message.add_attachment(forwarded)
            tags.append("forward")
        for part_index, part in enumerate(message.walk()):
            if part.is_multipart():
                part.set_boundary(f"lab-{identifier}-{part_index}")
        payload = smtp_bytes(message)
        path = f"eml/{i:05d}.eml"
        (destination / path).write_bytes(payload)
        rows.append({"id": identifier, "message_id": str(message["Message-ID"]), "file": path,
                     "sha256": digest(payload), "sender": source_address,
                     "to": [x.strip() for x in str(message["To"]).split(",")], "cc": cc, "bcc": bcc,
                     "scenario": scenario, "expected": expected, "features": features, "tags": tags,
                     "thread": thread, "ueba_expected": "requires-ready-profile" if scenario == "behavior" else None})
    manifest = {"schema": 1, "run": run, "seed": args.seed, "distribution": counts,
                "snapshot_sha256": digest(canonical(snapshot)), "rows": rows, "unverified": list(UNVERIFIED)}
    write(destination / "manifest.json", manifest)
    validate(destination)
    print(f"Создано {len(rows)} писем: {destination.resolve()}")


def validate(directory):
    directory = Path(directory)
    manifest = read(directory / "manifest.json")
    if digest(canonical(read(directory / "snapshot.json"))) != manifest["snapshot_sha256"]:
        raise ValueError("Снимок изменён")
    identifiers = set()
    for row in manifest["rows"]:
        path = (directory / row["file"]).resolve()
        if not path.is_relative_to(directory.resolve() / "eml"):
            raise ValueError("EML вне корпуса")
        data = path.read_bytes()
        message = BytesParser(policy=policy.default).parsebytes(data)
        if digest(data) != row["sha256"] or str(message["Message-ID"]) != row["message_id"]:
            raise ValueError("Изменён корпус")
        if row["message_id"] in identifiers or message.defects or "Bcc" in message:
            raise ValueError("Некорректный MIME/Message-ID/Bcc")
        identifiers.add(row["message_id"])
    if Counter(row["scenario"] for row in manifest["rows"]) != manifest["distribution"]:
        raise ValueError("Нарушено распределение")
    return manifest


def bridge(action, service, prefix=""):
    helper = (HERE / "runtime.py").read_text()
    observer = (ROOT / "scripts/smtp_benchmark_db.py").read_text()
    code = "import sys\nsys.argv=" + repr(["test-lab", action, prefix]) + "\nOBSERVER=" + repr(observer) + "\n" + helper
    command = (["docker", "exec", "-i", service[10:]] if service.startswith("container:") else
               ["docker", "compose", "--project-directory", str(ROOT), "exec", "-T", service])
    result = subprocess.run([*command, "python", "-c", code], capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise ValueError("Runtime adapter: " + result.stderr[-3000:])
    return json.loads(result.stdout)


def journal_rows(path):
    if not path.exists():
        return []
    # A torn last record is not silently discarded: resolve ambiguous delivery first.
    return [json.loads(line) for line in path.read_text().splitlines()]


def append(stream, value):
    stream.write(json.dumps(value, ensure_ascii=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def send(args):
    directory = Path(args.directory)
    manifest = validate(directory)
    endpoint = {"host": args.host, "port": args.port, "tls": args.tls, "ca": args.ca,
                "approved_target": args.approve_target, "username": args.username}
    if args.approve_target != f"{args.host}:{args.port}":
        raise ValueError("Нужно явное согласование --approve-target HOST:PORT")
    if args.interval < 0.1 or args.retries < 0:
        raise ValueError("Интервал >= 0.1 секунды, retries >= 0; это не нагрузочный тест")
    target_file = directory / "target.json"
    journal = directory / "delivery.jsonl"
    with (directory / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if target_file.exists():
            if read(target_file) != endpoint or not args.resume:
                raise ValueError("Повторный старт запрещён: используйте resume с прежней целью")
        else:
            if args.resume:
                raise ValueError("Нет начатого прогона")
            write(target_file, endpoint)
        history = journal_rows(journal)
        latest = {row["id"]: row for row in history}
        if any(row["status"] in {"sending", "uncertain"} for row in latest.values()):
            raise ValueError("Неопределённая доставка: сопоставьте с MailEvent, не повторяйте автоматически")
        selected = manifest["rows"]
        if args.duplicate:
            selected = [row for row in selected if row["id"] == args.duplicate]
            if not selected or latest.get(args.duplicate, {}).get("status") != "accepted":
                raise ValueError("Дедупликация: укажите ID ранее принятого письма")
        with journal.open("a") as log:
            for row in selected:
                if not args.duplicate and latest.get(row["id"], {}).get("status") == "accepted":
                    continue
                if (directory / "PAUSE").exists():
                    print("Пауза: удалите PAUSE и выполните resume")
                    return
                data = (directory / row["file"]).read_bytes()
                recipient = f"lab-{manifest['run']}-{row['id'].rsplit('-', 1)[1]}@benchmark.invalid"
                for attempt in range(args.retries + 1):
                    entry = {"id": row["id"], "recipient": recipient, "attempt": attempt + 1,
                             "duplicate_test": bool(args.duplicate), "at": datetime.now(timezone.utc).isoformat()}
                    append(log, entry | {"status": "sending"})
                    phase = "connect"
                    client = None
                    try:
                        context = ssl.create_default_context(cafile=args.ca)
                        if args.tls == "implicit":
                            client = smtplib.SMTP_SSL(args.host, args.port, timeout=30, context=context)
                        else:
                            client = smtplib.SMTP(args.host, args.port, timeout=30)
                            client.ehlo()
                            if args.tls == "starttls":
                                client.starttls(context=context)
                                client.ehlo()
                        if args.username:
                            if args.tls == "plain":
                                raise ValueError("Пароль запрещён без TLS")
                            client.login(args.username, os.environ["MICE_LAB_SMTP_PASSWORD"])
                        code, reply = client.mail(row["sender"])
                        if code != 250:
                            raise smtplib.SMTPResponseException(code, reply)
                        code, reply = client.rcpt(recipient)
                        if code not in {250, 251}:
                            raise smtplib.SMTPResponseException(code, reply)
                        phase = "data"
                        code, reply = client.data(data)
                        if code != 250:
                            raise smtplib.SMTPResponseException(code, reply)
                        append(log, entry | {"status": "accepted", "code": code})
                        break
                    except smtplib.SMTPResponseException as exc:
                        temporary = 400 <= exc.smtp_code < 500
                        append(log, entry | {"status": "temporary" if temporary else "rejected", "code": exc.smtp_code})
                        if not temporary or attempt == args.retries:
                            raise
                        time.sleep(max(args.interval, 2 ** attempt))
                    except (OSError, smtplib.SMTPException, ValueError, KeyError) as exc:
                        append(log, entry | {"status": "uncertain" if phase == "data" else "error", "error": type(exc).__name__})
                        raise
                    finally:
                        if client:
                            client.close()
                time.sleep(args.interval)


def report(args):
    directory = Path(args.directory)
    manifest = validate(directory)
    actual = read(args.actual)
    if actual.get("run") != manifest["run"] or actual.get("snapshot_sha256") != manifest["snapshot_sha256"]:
        raise ValueError("Результаты/конфигурация не соответствуют эталону")
    deliveries = journal_rows(directory / "delivery.jsonl")
    accepted = {row["id"] for row in deliveries if row["status"] == "accepted"}
    attempted = {row["id"] for row in deliveries if row["status"] == "sending"}
    metrics, failures, unchecked = {}, [], list(UNVERIFIED)
    processed = 0
    for row in manifest["rows"]:
        key = f"lab-{manifest['run']}-{row['id'].rsplit('-', 1)[1]}@benchmark.invalid"
        observed = actual["messages"].get(key)
        if not observed or observed.get("categories") is None:
            failures.append({"id": row["id"], "kind": "unverified", "reason": "Нет завершённого анализа"})
            continue
        processed += 1
        expected, found = set(row["expected"]["categories"]), set(observed["categories"])
        for category in expected | found:
            counts = metrics.setdefault(category, {"TP": 0, "FP": 0, "FN": 0})
            counts["TP" if category in expected & found else "FP" if category in found else "FN"] += 1
        reasons = []
        if expected != found:
            reasons.append({"categories": {"expected": sorted(expected), "actual": sorted(found)}})
        if observed["incident"] != row["expected"]["incident"]:
            reasons.append({"incident": {"expected": row["expected"]["incident"], "actual": observed["incident"]}})
        stages = [stage for stage in observed["stages"] if stage["status"] in {"DEAD", "CANCELLED"} or stage.get("error")]
        if stages:
            reasons.append({"stages": stages})
        if reasons:
            failures.append({"id": row["id"], "message_id": observed["message_id"],
                             "kind": "needs-triage", "reasons": reasons})
    for counts in metrics.values():
        tp, fp, fn = (counts[k] for k in ("TP", "FP", "FN"))
        counts.update(precision=tp / (tp + fp) if tp + fp else None,
                      recall=tp / (tp + fn) if tp + fn else None,
                      f1=2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None)
    result = {"run": manifest["run"], "counts": {"generated": len(manifest["rows"]), "attempted": len(attempted),
              "smtp_accepted": len(accepted), "observed": len(actual["messages"]), "processed": processed,
              "unprocessed": len(manifest["rows"]) - processed}, "categories": metrics, "failures": failures,
              "unverified": unchecked, "evidence": actual.get("evidence", {}),
              "classification": {"mice_defects": [], "fixture_errors": [], "needs_triage": len(failures)},
              "note": "Несовпадение не объявляется дефектом до проверки данных и настроек. Незавершённые письма не участвуют в метриках."}
    write(directory / "report.json", result)
    print(json.dumps(result["counts"], ensure_ascii=False))
    return bool(failures)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="Снимок настроек READ ONLY")
    snapshot.add_argument("--service", default="web")
    snapshot.add_argument("--output", required=True)
    generator = commands.add_parser("generate")
    generator.add_argument("--snapshot", required=True)
    generator.add_argument("--plan", required=True)
    generator.add_argument("--output", required=True)
    generator.add_argument("--count", type=int, choices=(50, 5000), default=5000)
    generator.add_argument("--seed", type=int, default=20261219)
    check = commands.add_parser("validate")
    check.add_argument("directory")
    for name in ("send", "resume"):
        sender = commands.add_parser(name)
        sender.add_argument("directory")
        sender.add_argument("--host", required=True)
        sender.add_argument("--port", type=int, required=True)
        sender.add_argument("--tls", choices=("starttls", "implicit", "plain"), default="starttls")
        sender.add_argument("--ca")
        sender.add_argument("--username")
        sender.add_argument("--approve-target", required=True)
        sender.add_argument("--interval", type=float, default=1)
        sender.add_argument("--retries", type=int, default=3)
        sender.add_argument("--duplicate", help="Только одна повторная доставка ранее принятого ID")
        sender.set_defaults(resume=name == "resume")
    collect = commands.add_parser("collect")
    collect.add_argument("directory")
    collect.add_argument("--service", default="web")
    summary = commands.add_parser("report")
    summary.add_argument("directory")
    summary.add_argument("--actual", required=True)
    args = parser.parse_args(argv)
    if args.command == "snapshot":
        output = Path(args.output)
        if output.exists():
            raise ValueError("Снимок уже существует")
        write(output, bridge("snapshot", args.service))
    elif args.command == "generate":
        generate(args)
    elif args.command == "validate":
        print(f"OK: {len(validate(args.directory)['rows'])} EML")
    elif args.command in {"send", "resume"}:
        send(args)
    elif args.command == "collect":
        directory = Path(args.directory)
        manifest = validate(directory)
        actual = bridge("collect", args.service, f"lab-{manifest['run']}-")
        actual["run"] = manifest["run"]
        if actual["snapshot_sha256"] != manifest["snapshot_sha256"]:
            raise ValueError("Настройки MICE изменились: отчёт несопоставим; эталон не перезаписывается")
        write(directory / "actual.json", actual)
    elif args.command == "report":
        return int(report(args))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError, smtplib.SMTPException) as error:
        sys.exit(str(error))