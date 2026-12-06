#!/usr/bin/env python3
"""Проверка тестовой установки MICE через штатный SMTP-коллектор.

1. Положите .eml/.msg в одну папку, например scripts/mail-test. Можно использовать
   подпапки. Имена в разметке — пути относительно этой папки с разделителем /.
2. Скопируйте smtp_benchmark.labels.example.json в smtp_benchmark.labels.json
   рядом со скриптом и замените записи своими. Формат — JSON-объект:
     {"passport.eml": {"categories": ["RU_PASSPORT"], "incident": true},
      "clean.msg": {"categories": [], "incident": false},
      "subdir/contract.eml": {"incident": true}}
   categories — полный ожидаемый набор категорий анализа (коды или точные
   названия из MICE, независимо от срабатывания политики). [] означает ни одной.
   incident — ожидаемое наличие инцидента при текущих политиках MICE.
   Пропустите поле, если его не нужно проверять. Письма без записи в разметке
   участвуют только в проверке прохождения пайплайна и замерах. Файл необязателен.
   Список кодов и названий: python3 scripts/smtp_benchmark.py --list-categories
3. Запустите python3 scripts/smtp_benchmark.py scripts/mail-test для проверки.
   Затем повторите команду с --apply для необратимой очистки и прогона.
   Резервная копия не создаётся. Используйте выделенную тестовую установку,
   исключите другой входящий SMTP-трафик. Включённые интеграции MICE доставляют
   уведомления штатно. Контейнерные журналы Docker остаются доступны.

Отчёты summary.json и messages.csv появляются в каталоге прогона. CSV содержит
отдельную строку на файл, summary.json — сводку и подробности по этапам.
Слишком длинные строки заголовков EML сворачиваются по правилам SMTP с
сохранением их значений. Длинные строки в теле письма выявляются до очистки.
Ненулевой код выхода означает ошибку выполнения, частичный результат, тайм-аут
или несовпадение с разметкой. SMTP-сессия открывается для каждого письма.
"""

import argparse
import csv
import fcntl
import hashlib
import inspect
import json
import math
import re
import smtplib
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path
from uuid import uuid4

DIRECTORY = Path(__file__).resolve().parent
ROOT = DIRECTORY.parent
COMPOSE = ["docker", "compose", "--project-directory", str(ROOT), "-f", str(ROOT / "compose.yaml")]
HELPER = DIRECTORY / "smtp_benchmark_db.py"
MAIL_SUFFIXES = {".eml", ".msg"}
SMTP_LINE_BYTES = 998  # RFC 5321 allows 1000 octets including CRLF.
NON_WRITERS = {"db", "rabbitmq", "parser", "converter", "ocr-parser", "ocr-surya", "ocr-surya-gateway", "frontend"}
DELAYED = {"web", "directory-import"}
SENDER = "mice-check@benchmark.invalid"


def command(args, data=None, timeout=90):
    result = subprocess.run(COMPOSE + args, input=data, capture_output=True, timeout=timeout)
    if result.returncode:
        details = (result.stderr or result.stdout).decode(errors="replace").strip().splitlines()
        raise RuntimeError(f"Docker Compose {' '.join(args[:3])}: " + (details[-1] if details else str(result.returncode)))
    return result.stdout


def database(action, *args, offline=False):
    service = ["run", "--rm", "--no-deps", "--pull", "never", "-T", "--entrypoint", "python", "publisher"] if offline else [
        "exec", "-T", "publisher", "python"
    ]
    output = command([*service, "-", action, *args], HELPER.read_bytes(), timeout=1800 if offline else 90)
    return json.loads(output)


def running_services():
    raw = command(["ps", "--status", "running", "--format", "json"]).decode().strip()
    rows = json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines()]
    return {row["Service"] for row in rows}


def queue_state(names):
    fields = ["name", "consumers", "messages_ready", "messages_unacknowledged"]
    output = command(["exec", "-T", "rabbitmq", "rabbitmqctl", "list_queues", "-p", "mice", "--formatter=json", *fields])
    rows = json.loads(output[output.index(b"["):output.rindex(b"]") + 1])
    return {row["name"]: row for row in rows
            if row["name"] in names or re.fullmatch(r"celery_delayed_\d+", row["name"])}


def check_quiet_queues(queues):
    busy = [name for name, row in queues.items() if row["consumers"] or row["messages_unacknowledged"]]
    if busy:
        raise RuntimeError("Активные потребители или неподтверждённые задачи RabbitMQ: " + ", ".join(sorted(busy)))


def purge_queues(names, queues):
    # Celery delayed-delivery queues dead-letter from higher levels down.
    delayed = sorted((name for name in queues if name.startswith("celery_delayed_")),
                     key=lambda name: int(name.rsplit("_", 1)[1]), reverse=True)
    return database("purge", *delayed, *sorted(names.intersection(queues)), offline=True)


def msg_to_mime():
    """Runs in the parser container, where extract-msg is already installed."""
    import hashlib
    import mimetypes
    import re
    import sys
    from email import policy
    from email.message import EmailMessage
    from email.parser import HeaderParser
    from email.utils import format_datetime

    from bs4 import BeautifulSoup
    from extract_msg import openMsg

    data = sys.stdin.buffer.read()
    with openMsg(data) as msg:
        message = EmailMessage(policy=policy.SMTP)
        for name, value in msg.header.items():
            if value and name.lower() != "mime-version" and not name.lower().startswith("content-"):
                unfolded = re.sub(r"\r?\n[ \t]+", " ", str(value))
                # Preserve parsed encoded words as well as native Unicode headers.
                header = HeaderParser(policy=policy.default).parsestr(f"{name}: {unfolded}\n\n")[name]
                message[name] = header
        for name, value in (("Subject", msg.subject), ("From", msg.sender), ("To", msg.to),
                            ("Cc", msg.cc), ("Bcc", msg.bcc), ("Message-ID", msg.messageId),
                            ("Date", format_datetime(msg.date) if msg.date else None)):
            if value and name not in message:
                message[name] = value
        message.set_content(msg.body or "")
        if msg.rtfBody or msg.getStream("__substg1.0_10130102") is not None:
            html = msg.htmlBody
            if html:
                message.add_alternative(BeautifulSoup(html, "html.parser").decode(), subtype="html")
        for item in msg.attachments:
            payload = item.data
            if not isinstance(payload, bytes):
                raise ValueError("Вложенный объект Outlook нельзя перенести в MIME без потери данных")
            name = item.longFilename or item.shortFilename or "attachment"
            mime = item.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"
            if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
                mime = "application/octet-stream"
            cid = getattr(item, "cid", None)
            message.add_attachment(payload, *mime.split("/"), filename=name, cid=f"<{cid.strip('<>')}>" if cid else None)
        for index, part in enumerate(message.walk()):
            if part.is_multipart():
                part.set_boundary(f"mice-{hashlib.sha256(data).hexdigest()}-{index}")
        sys.stdout.buffer.write(message.as_bytes())


def smtp_bytes(data):
    data = re.sub(rb"\r\n|\n|\r", b"\r\n", data)
    return data if data.endswith(b"\r\n") else data + b"\r\n"


def fold_smtp_headers(data):
    if not any(len(line) > SMTP_LINE_BYTES for line in data.split(b"\r\n")):
        return data
    headers, separator, body = data.partition(b"\r\n\r\n")
    if not separator or any(len(line) > SMTP_LINE_BYTES for line in body.split(b"\r\n")):
        raise ValueError(f"в теле письма есть строка длиннее {SMTP_LINE_BYTES} байт")

    parser = BytesHeaderParser(policy=policy.default)
    smtp_policy = policy.SMTP.clone(refold_source="all")
    fields = re.split(rb"\r\n(?=[^ \t])", headers)
    for index, field in enumerate(fields):
        if all(len(line) <= SMTP_LINE_BYTES for line in field.split(b"\r\n")):
            continue
        original = parser.parsebytes(field + separator)
        items = list(original.raw_items())
        if len(items) != 1:
            raise ValueError("не удалось разобрать длинный заголовок SMTP")
        name, raw_value = items[0]
        folded = smtp_policy.fold_binary(name, raw_value).removesuffix(b"\r\n")
        if (any(len(line) > SMTP_LINE_BYTES for line in folded.split(b"\r\n"))
                or str(parser.parsebytes(folded + separator)[name]) != str(original[name])):
            raise ValueError(f"не удалось свернуть SMTP-заголовок {name} с сохранением значения")
        fields[index] = folded
    return b"\r\n".join(fields) + separator + body


def prepare(files, folder, staging, max_bytes):
    rows = []
    for index, file in enumerate(files):
        name = file.relative_to(folder).as_posix()
        try:
            data = file.read_bytes()
            if file.suffix.lower() == ".msg":
                converter = inspect.getsource(msg_to_mime) + "\nmsg_to_mime()"
                data = command(["exec", "-T", "parser", "python", "-c", converter], data)
            header = BytesHeaderParser(policy=policy.default).parsebytes(data)
            if not any(header.get(key) for key in ("From", "To", "Subject", "Message-ID")):
                raise ValueError("не распознано MIME-письмо")
            data = smtp_bytes(data)
            wire = fold_smtp_headers(data)
            if len(wire) > max_bytes:
                raise ValueError(f"{len(wire)} байт превышают лимит SMTP {max_bytes} байт")
            (staging / str(index)).write_bytes(wire)
            rows.append({"file": name, "format": file.suffix.lower()[1:], "bytes": len(wire),
                         "smtp_headers_refolded": wire != data, "smtp_sha256": hashlib.sha256(wire).hexdigest()})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
    return rows


def distinct_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Повторяющийся ключ в разметке: {key}")
        result[key] = value
    return result


def read_labels(path, filenames, categories, aliases):
    if path is None:
        return {}
    rows = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=distinct_keys)
    if not isinstance(rows, dict):
        raise ValueError("Разметка должна быть JSON-объектом с путями к письмам.")
    names = {name: code for code, name in categories.items()}
    for name, expected in rows.items():
        if name not in filenames:
            raise ValueError(f"Файл из разметки отсутствует во входной папке: {name}")
        if not isinstance(expected, dict) or not expected or expected.keys() - {"categories", "incident"}:
            raise ValueError(f"{name}: укажите categories, incident или оба поля.")
        if "incident" in expected and type(expected["incident"]) is not bool:
            raise ValueError(f"{name}: incident должен быть true или false.")
        if "categories" in expected:
            values = expected["categories"]
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                raise ValueError(f"{name}: categories должен быть массивом строк.")
            codes = set()
            for value in values:
                code = value if value in categories else names.get(value, value)
                code = aliases.get(code, code)
                if code not in categories:
                    raise ValueError(f"{name}: неизвестная категория {value!r}. Используйте --list-categories.")
                codes.add(code)
            expected["categories"] = sorted(codes)
    return rows


def connect_smtp(endpoint, use_tls, ca, timeout):
    client = smtplib.SMTP(*endpoint, timeout=timeout)
    try:
        code, reply = client.ehlo()
        if code != 250:
            raise smtplib.SMTPResponseException(code, reply)
        if use_tls:
            client.starttls(context=ssl.create_default_context(cafile=ca))
            code, reply = client.ehlo()
            if code != 250:
                raise smtplib.SMTPResponseException(code, reply)
        return client
    except BaseException:
        client.close()
        raise


def smtp_connection(args, config):
    addresses = command(["port", "smtp", "2525"]).decode().splitlines()
    if not addresses:
        raise ValueError("Для SMTP-сервиса отсутствует опубликованный порт 2525.")
    address, port = addresses[0].rsplit(":", 1)
    address = address.strip("[]")
    host = args.smtp_host or {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address, address)
    return (host, int(port)), config["starttls"], args.ca_file, args.smtp_timeout


def envelope(client, recipient):
    reply = client.mail(SENDER)
    if reply[0] != 250:
        raise smtplib.SMTPResponseException(*reply)
    reply = client.rcpt(recipient)
    if reply[0] not in {250, 251}:
        raise smtplib.SMTPResponseException(*reply)


def probe(smtp, wait=0):
    deadline = time.monotonic() + wait
    while True:
        try:
            client = connect_smtp(*smtp)
            try:
                envelope(client, "mice-check-probe@benchmark.invalid")
            finally:
                client.close()
            return
        except (OSError, smtplib.SMTPException) as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"SMTP {smtp[0]} недоступен для приёма: {exc}") from exc
            time.sleep(2)


def send(index, row, staging, smtp, prefix):
    data = (staging / str(index)).read_bytes()
    row["recipient"] = f"{prefix}{index}@benchmark.invalid"
    start = time.perf_counter()
    client = None
    phase = "connect"
    try:
        client = connect_smtp(*smtp)
        phase = "envelope"
        envelope(client, row["recipient"])
        phase = "data"
        code, reply = client.data(data)
        row.update(smtp_code=code, smtp_reply=reply.decode(errors="replace"), smtp_status="accepted" if code == 250 else "rejected")
    except smtplib.SMTPResponseException as exc:
        row.update(smtp_code=exc.smtp_code, smtp_reply=exc.smtp_error.decode(errors="replace"), smtp_status="rejected")
    except (OSError, smtplib.SMTPException) as exc:
        row.update(smtp_reply=str(exc), smtp_status="uncertain" if phase == "data" else "error")
    finally:
        row["smtp_seconds"] = round(time.perf_counter() - start, 6)
        if client:
            client.close()


def compare(row, expected):
    row["expected"] = expected
    if expected is None:
        return
    actual = row.get("categories")
    if actual is not None and "categories" in expected:
        row["missing_categories"] = sorted(set(expected["categories"]) - set(actual))
        row["extra_categories"] = sorted(set(actual) - set(expected["categories"]))
    mismatch = row.get("missing_categories") or row.get("extra_categories") or (
        "incident" in expected and row.get("incident") != expected["incident"]
    )
    row["label_status"] = ("mismatch" if mismatch else "match") if row["status"] == "ANALYZED" else "inconclusive"


def measure(rows, staging, smtp, prefix, args, summary):
    probe(smtp, wait=60)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        futures = [pool.submit(send, index, row, staging, smtp, prefix) for index, row in enumerate(rows)]
        try:
            for future in futures:
                future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    summary["send_seconds"] = round(time.perf_counter() - started, 6)
    deadline = time.monotonic() + args.timeout
    waiting = {row["recipient"]: row for row in rows if row["smtp_status"] in {"accepted", "uncertain"}}
    print(f"Отправлено через SMTP: {sum(row['smtp_status'] == 'accepted' for row in rows)}/{len(rows)}", flush=True)
    previous = None
    while waiting:
        observations = database("observe", prefix)
        for recipient, row in list(waiting.items()):
            result = observations.get(recipient)
            if result:
                row.update(result)
                if result["status"] != "PENDING":
                    del waiting[recipient]
        if previous != len(waiting):
            print(f"Ожидают результата MICE: {len(waiting)}", flush=True)
            previous = len(waiting)
        remaining = deadline - time.monotonic()
        if not waiting or remaining <= 0:
            break
        time.sleep(min(args.poll_interval, remaining))
    for row in waiting.values():
        row["status"] = "TIMEOUT"


def distribution(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    return {"n": len(values), "median": round(statistics.median(values), 6),
            "p95": values[math.ceil(0.95 * len(values)) - 1], "max": values[-1]}


def write_reports(output, summary, rows, labels):
    for row in rows:
        row.setdefault("status", "SMTP_ERROR" if row.get("smtp_status") in {"error", "rejected"} else "NOT_FINISHED")
        compare(row, labels.get(row["file"]))
    summary.update(
        total=len(rows), smtp_statuses=dict(Counter(row.get("smtp_status", "not_sent") for row in rows)),
        processing_statuses=dict(Counter(row["status"] for row in rows)),
        labels=dict(Counter(row["label_status"] for row in rows if "label_status" in row)),
        duplicate_deliveries=sum(row.get("duplicate", False) for row in rows),
        timing_seconds={key: distribution(row.get(key) for row in rows
                                           if row.get("smtp_status") == "accepted" or key != "smtp_seconds")
                        for key in ("smtp_seconds", "queue_seconds", "analysis_seconds", "processing_seconds")},
        messages=rows,
    )
    if summary.get("send_seconds"):
        summary["accepted_per_second"] = round(summary["smtp_statuses"].get("accepted", 0) / summary["send_seconds"], 3)
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    columns = list(dict.fromkeys(key for row in rows for key in row))
    with (output / "messages.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict, bool)) else value
                             for key, value in row.items()})


def run_check(args, staging):
    if "publisher" not in running_services():
        raise ValueError("Запустите сервис MICE publisher для проверки конфигурации.")
    config = database("inspect")
    if args.list_categories:
        for code, name in config["categories"].items():
            print(f"{code}\t{name}")
        return 0
    folder = args.folder.resolve()
    files = sorted(path for path in folder.rglob("*") if path.suffix.lower() in MAIL_SUFFIXES and path.is_file() and not path.is_symlink())
    if not files:
        raise ValueError(f"В папке нет файлов EML или MSG: {folder}")
    labels_path = args.labels
    if labels_path is None and (DIRECTORY / "smtp_benchmark.labels.json").is_file():
        labels_path = DIRECTORY / "smtp_benchmark.labels.json"
    labels = read_labels(labels_path, {file.relative_to(folder).as_posix() for file in files}, config["categories"], config["aliases"])
    if not config["smtp"]["enabled"]:
        raise ValueError("Приём почты приостановлен в настройках SMTP MICE.")
    running = running_services()
    required = {"smtp", "publisher", "rabbitmq", "parser", "policy", *config["analysis_workers"]}
    if required - running:
        raise ValueError("Для прогона нужны запущенные сервисы: " + ", ".join(sorted(required - running)))
    probe(smtp_connection(args, config["smtp"]))
    preparation_started = time.perf_counter()
    rows = prepare(files, folder, staging, config["smtp"]["max_bytes"])
    preparation_seconds = round(time.perf_counter() - preparation_started, 6)
    queue_names = set(config["queues"])
    queues = queue_state(queue_names)
    preview = {"files": len(rows), "labelled": len(labels), "delete_from_database": config["rows"],
               "legal_hold": config["legal_hold"], "messages_in_queues": sum(row["messages_ready"] + row["messages_unacknowledged"] for row in queues.values()),
               "notifications_enabled": config["notifications_enabled"]}
    print(json.dumps(preview, ensure_ascii=False, indent=2), flush=True)
    if config["legal_hold"]:
        raise ValueError("В базе есть письма с legal hold. Очистка отменена.")
    if not args.apply:
        print("Предварительная проверка завершена. Для очистки и отправки добавьте --apply.")
        return 0
    run_id = uuid4().hex[:16]
    output = args.output or ROOT / "test-data" / "smtp-benchmark-results" / run_id
    output.mkdir(parents=True, exist_ok=False)
    summary = {"run_id": run_id, "started_at": datetime.now().astimezone().isoformat(), "preview": preview,
               "parallel": args.parallel, "preparation_seconds": preparation_seconds,
               "labels_file": str(labels_path) if labels_path else None}
    paused = running - NON_WRITERS
    try:
        command(["stop", "-t", "30", *sorted(paused)], timeout=120)
        queues = queue_state(queue_names)
        check_quiet_queues(queues)
        summary["deleted"] = database("clean", offline=True)
        summary["purged_queues"] = purge_queues(queue_names, queues)
        resume = paused - DELAYED
        command(["start", *sorted(resume)], timeout=120)
        paused -= resume
        smtp = smtp_connection(args, config["smtp"])
        measure(rows, staging, smtp, f"mice-check-{run_id}-", args, summary)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        summary["run_error"] = str(exc) or "Прервано пользователем"
    finally:
        if paused:
            try:
                command(["start", *sorted(paused)], timeout=120)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                summary["restart_error"] = str(exc)
        summary["finished_at"] = datetime.now().astimezone().isoformat()
        write_reports(output, summary, rows, labels)
    print(f"Отчёт: {output.resolve()}")
    highlights = ("preparation_seconds", "send_seconds", "accepted_per_second", "timing_seconds", "smtp_statuses", "processing_statuses",
                  "labels", "duplicate_deliveries", "run_error", "restart_error")
    print(json.dumps({key: summary[key] for key in highlights if key in summary}, ensure_ascii=False, indent=2))
    return int(bool(summary.get("run_error") or summary.get("restart_error") or any(
        row["status"] != "ANALYZED" or row.get("smtp_status") != "accepted" or row.get("label_status") == "mismatch"
        for row in rows
    )))


def positive(value):
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("укажите целое число больше нуля")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, nargs="?", help="папка с EML/MSG")
    parser.add_argument("--apply", action="store_true", help="подтвердить очистку базы и начать прогон")
    parser.add_argument("--labels", type=Path, help="путь к файлу разметки")
    parser.add_argument("--list-categories", action="store_true", help="показать коды и названия категорий")
    parser.add_argument("--output", type=Path, help="новый каталог для отчёта")
    parser.add_argument("--parallel", type=positive, default=1, help="число параллельных SMTP-сессий")
    parser.add_argument("--smtp-timeout", type=positive, default=30, help="тайм-аут SMTP в секундах")
    parser.add_argument("--timeout", type=positive, default=1800, help="максимальное ожидание обработки после отправки, в секундах")
    parser.add_argument("--poll-interval", type=positive, default=3, help="интервал опроса базы в секундах")
    parser.add_argument("--smtp-host", help="имя опубликованного SMTP-адреса для проверки STARTTLS")
    parser.add_argument("--ca-file", help="путь к доверенному CA или сертификату SMTP для STARTTLS")
    args = parser.parse_args()
    if not args.folder and not args.list_categories:
        parser.error("укажите папку с письмами или --list-categories")
    try:
        lock_name = "mice-smtp-benchmark-" + hashlib.sha256(str(ROOT).encode()).hexdigest()[:16]
        lock = Path(tempfile.gettempdir()) / lock_name
        try:
            lock.touch(mode=0o644, exist_ok=False)
        except FileExistsError:
            pass
        with lock.open("rb") as handle, tempfile.TemporaryDirectory(prefix="mice-smtp-benchmark-") as staging:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Для этой установки уже запущена проверка.") from exc
            return run_check(args, Path(staging))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Проверка прервана. {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
