"""Bounded read-only LDAPS access. No secrets in errors or application settings."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import ssl
import time
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

CONFIG_DIR = Path("/run/mice-ad")
MAX_PEOPLE = 1000
MAX_ALIASES = 5000
PAGE_SIZE = 200
PAGING_OID = "1.2.840.113556.1.4.319"
ATTRIBUTES = ["objectGUID", "displayName", "department", "mail", "proxyAddresses",
              "msExchRecipientTypeDetails"]
# Use a dedicated employee OU and exclude disabled users. Referrals are never followed.
PEOPLE_FILTER = ("(&(objectCategory=person)(objectClass=user)"
                 "(!(userAccountControl:1.2.840.113556.1.4.803:=2)))")
HUMAN_MAILBOX_TYPES = {0, 1, 128}


class DirectoryError(ValueError):
    pass


@dataclass(frozen=True)
class DirectoryConfig:
    source: str
    host: str
    base_dn: str = field(repr=False)
    bind_dn: str = field(repr=False)
    password: str = field(repr=False)
    ca_file: str = field(repr=False)


@dataclass(frozen=True, order=True)
class Person:
    key: str
    name: str
    department: str
    addresses: tuple


def _read(path, limit):
    with path.open("rb") as stream:
        value = stream.read(limit + 1)
    if not value or len(value) > limit:
        raise ValueError("Invalid configuration file size")
    return value.decode("utf-8")


def load_config(directory=CONFIG_DIR):
    if not directory.exists():
        return None
    try:
        payload = json.loads(_read(directory / "config.json", 8192))
        source = str(UUID(payload["source_id"]))
        host = payload["host"].strip().rstrip(".").lower().encode("idna").decode("ascii")
        if not (1 <= len(host) <= 253 and "." in host and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name) for name in host.split(".")
        )):
            raise ValueError("Invalid host")
        base = payload["base_dn"].strip()
        bind = payload["bind_dn"].strip()
        secret = _read(directory / "password", 4096).rstrip("\r\n")
        ca = directory / "ca.pem"
        if not base or not bind or not secret or not ca.is_file():
            raise ValueError("Missing LDAPS setting")
        return DirectoryConfig(source, host, base, bind, secret, str(ca))
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        raise DirectoryError("Проверьте параметры LDAPS и доступ к файлам подключения.") from None


def _single(raw, name):
    values = raw.get(name.lower(), [])
    if len(values) > 1:
        raise ValueError("Malformed AD attribute")
    return values[0] if values else b""


def _text(raw, name):
    return _single(raw, name).decode("utf-8").strip()


def _address(value):
    value = value.strip().lower()
    if not value.isascii() or len(value) > 254:
        return None
    try:
        validate_email(value)
    except ValidationError:
        return None
    return value


def parse_people(rows, source):
    people, known = [], set()
    alias_count = 0
    for row in rows:
        try:
            raw = {name.lower(): value for name, value in row["raw_attributes"].items()}
            if any(";range=" in name for name in raw):
                raise ValueError("Partial range")
            mailbox_type = _text(raw, "msExchRecipientTypeDetails")
            if mailbox_type and int(mailbox_type) not in HUMAN_MAILBOX_TYPES:
                continue
            guid = str(UUID(bytes_le=_single(raw, "objectGUID")))
            if guid in known:
                raise ValueError("Duplicate objectGUID")
            known.add(guid)
            name = _text(raw, "displayName")
            department = _text(raw, "department")
            if not name or len(name) > 200 or len(department) > 200:
                continue
            aliases = [_text(raw, "mail")]
            for val in raw.get("proxyaddresses", []):
                scheme, _, address = val.decode("utf-8").partition(":")
                if scheme.casefold() == "smtp":
                    aliases.append(address)
            addresses = tuple(sorted({address for val in aliases if (address := _address(val))}))
            alias_count += len(addresses)
            if alias_count > MAX_ALIASES:
                raise ValueError("Too many aliases")
            if addresses:
                people.append(Person(source + ":" + guid, name, department, addresses))
        except (KeyError, AttributeError, TypeError, ValueError):
            raise DirectoryError("AD вернула неподдерживаемые или неполные данные. Импорт отменён.") from None
    return sorted(people)


def read_directory(config):
    try:
        from ldap3 import Connection, NONE, Server, SUBTREE, Tls
    except ImportError:
        raise DirectoryError("В образе web отсутствует зависимость ldap3.") from None
    connection = None
    try:
        tls = Tls(validate=ssl.CERT_REQUIRED, version=ssl.PROTOCOL_TLS_CLIENT,
                  ca_certs_file=config.ca_file, sni=config.host)
        server = Server(config.host, port=636, use_ssl=True, tls=tls, get_info=NONE,
                        connect_timeout=3)
        connection = Connection(server, user=config.bind_dn, password=config.password, read_only=True,
                                auto_referrals=False, auto_range=False, receive_timeout=4,
                                raise_exceptions=True, return_empty_attributes=False)
        if not connection.bind():
            raise ValueError("Bind failed")
        start = time.monotonic()
        result, seen, cookie = [], set(), None
        for _ in range((MAX_PEOPLE // PAGE_SIZE) + 2):
            if time.monotonic() - start > 12:
                raise ValueError("Directory read deadline")
            if not connection.search(config.base_dn, PEOPLE_FILTER, search_scope=SUBTREE,
                                     attributes=ATTRIBUTES, time_limit=4, paged_size=PAGE_SIZE,
                                     paged_criticality=True, paged_cookie=cookie):
                # ldap3 returns False for an empty successful result.
                if connection.result.get("result") != 0:
                    raise ValueError("Directory search failed")
            response = connection.response or []
            if connection.result.get("result") != 0 or any(r["type"] != "searchResEntry" for r in response):
                raise ValueError("Incomplete result")
            result.extend(response)
            if len(result) > MAX_PEOPLE:
                raise DirectoryError("Слишком много сотрудников. Укажите более узкий OU.")
            cookie = connection.result["controls"][PAGING_OID]["value"]["cookie"]
            if not cookie:
                return parse_people(result, config.source)
            if cookie in seen:
                raise ValueError("Repeated directory page")
            seen.add(cookie)
        raise ValueError("Incomplete directory result")
    except DirectoryError:
        raise
    except Exception:
        raise DirectoryError("Не удалось полностью прочитать AD. Проверьте LDAPS, сертификат и учётную запись.") from None
    finally:
        if connection is not None:
            try:
                connection.unbind()
            except Exception:
                pass
