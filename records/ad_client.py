"""Bounded read-only LDAPS access. No secrets in errors or application settings."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import ssl
import time
from uuid import UUID, uuid5

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

CONFIG_DIR = Path("/run/mice-ad")
MAX_PEOPLE = 12000
MAX_ALIASES = 40000
PAGE_SIZE = 500
PAGING_OID = "1.2.840.113556.1.4.319"
ATTRIBUTES = ["objectGUID", "displayName", "department", "mail", "proxyAddresses",
              "msExchRecipientTypeDetails", "title", "sAMAccountName", "telephoneNumber",
              "company", "manager", "userAccountControl"]
# Use a dedicated employee OU and exclude disabled users. Referrals are never followed.
PEOPLE_FILTER = ("(&(objectCategory=person)(objectClass=user)"
                 "(!(userAccountControl:1.2.840.113556.1.4.803:=2)))")
HUMAN_MAILBOX_TYPES = {0, 1, 128}
PROVIDERS = (("ad", "Active Directory"), ("samba", "Samba AD"), ("openldap", "OpenLDAP"),
             ("freeipa", "FreeIPA"), ("ldap", "Универсальный LDAP"))
AD_PROVIDERS = {"ad", "samba"}
AD_MAP = {"id": "objectGUID", "name": "displayName", "department": "department", "mail": "mail",
          "aliases": "proxyAddresses", "position": "title", "login": "sAMAccountName",
          "phone": "telephoneNumber", "organization": "company", "manager": "manager"}
LDAP_MAP = {"id": "entryUUID", "name": "cn", "department": "ou", "mail": "mail",
            "aliases": "", "position": "title", "login": "uid", "phone": "telephoneNumber",
            "organization": "o", "manager": "manager"}
FREEIPA_MAP = {**LDAP_MAP, "id": "ipaUniqueID", "department": "departmentNumber", "organization": "o"}
ATTRIBUTE_KEYS = tuple(AD_MAP)


def default_mapping(provider):
    return dict(AD_MAP if provider in AD_PROVIDERS else FREEIPA_MAP if provider == "freeipa" else LDAP_MAP)


def default_filter(provider):
    return "(&(objectCategory=person)(objectClass=user))" if provider in AD_PROVIDERS else "(objectClass=inetOrgPerson)"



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
    provider: str = "ad"
    protocol: str = "ldaps"
    port: int = 636
    ca_pem: str = field(default="", repr=False)
    search_filter: str = field(default="", repr=False)
    attribute_map: dict = field(default_factory=dict, repr=False)
    revision: int = 0


@dataclass(frozen=True, order=True)
class Person:
    key: str
    name: str
    department: str
    addresses: tuple
    position: str = ""
    login: str = ""
    phone: str = ""
    organization: str = ""
    manager: str = ""
    primary: str = ""
    active: bool = True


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


def parse_people(rows, source, provider="ad", mapping=None, *, web=False):
    people, known = [], set()
    mapping = {**default_mapping(provider), **(mapping or {})}
    alias_count = 0

    def value(raw, key, limit=200):
        attribute = mapping.get(key)
        return _text(raw, attribute)[:limit] if attribute else ""

    for row in rows:
        try:
            raw = {name.lower(): item for name, item in row["raw_attributes"].items()}
            if any(";range=" in name for name in raw):
                raise ValueError("Partial range")
            is_ad = provider in AD_PROVIDERS
            if is_ad:
                mailbox_type = _text(raw, "msExchRecipientTypeDetails")
                if mailbox_type and int(mailbox_type) not in HUMAN_MAILBOX_TYPES:
                    continue
            stable = _single(raw, mapping["id"])
            if not stable:
                raise ValueError("Missing stable ID")
            if mapping["id"].lower() == "objectguid":
                guid = str(UUID(bytes_le=stable))
            else:
                identifier = stable.decode("utf-8").strip()
                if not identifier:
                    raise ValueError("Missing stable ID")
                try:
                    guid = str(UUID(identifier))
                except ValueError:
                    guid = str(uuid5(UUID(source), identifier))
            if guid in known:
                raise ValueError("Duplicate directory ID")
            known.add(guid)
            name, department = value(raw, "name"), value(raw, "department")
            if not name:
                continue
            # Generic LDAP mail is commonly multivalued; do not throw away aliases.
            mail_values = raw.get(mapping["mail"].lower(), [])
            aliases = [item.decode("utf-8") for item in mail_values]
            primary = _address(aliases[0]) if aliases else None
            if mapping.get("aliases"):
                for val in raw.get(mapping["aliases"].lower(), []):
                    item = val.decode("utf-8")
                    scheme, sep, address = item.partition(":")
                    if sep:
                        if scheme.casefold() == "smtp":
                            aliases.append(address)
                            if scheme == "SMTP":
                                primary = _address(address)
                    elif not is_ad:
                        aliases.append(item)
            addresses = tuple(sorted({address for val in aliases if (address := _address(val))}))
            alias_count += len(addresses)
            if alias_count > MAX_ALIASES:
                raise ValueError("Too many aliases")
            if addresses or web:
                enabled = not (int(_text(raw, "userAccountControl") or "0") & 2) if is_ad else True
                if provider == "freeipa":
                    enabled = _text(raw, "nsAccountLock").lower() not in {"true", "1"}
                people.append(Person(source + ":" + guid, name, department, addresses,
                                     value(raw, "position"), value(raw, "login"), value(raw, "phone", 100),
                                     value(raw, "organization"), value(raw, "manager", 300),
                                     primary if web and primary in addresses else "", enabled))
        except (KeyError, AttributeError, TypeError, ValueError):
            raise DirectoryError("Каталог вернул неподдерживаемые или неполные данные. Импорт отменён.") from None
    return sorted(people, key=lambda person: person.key)


def read_directory(config):
    try:
        from ldap3 import Connection, NONE, Server, SUBTREE, Tls
    except ImportError:
        raise DirectoryError("В образе web отсутствует зависимость ldap3.") from None
    if config.protocol not in {"ldaps", "starttls", "ldap"}:
        raise DirectoryError("Неизвестный протокол каталога.")
    connection = None
    try:
        tls_options = {"validate": ssl.CERT_REQUIRED, "version": ssl.PROTOCOL_TLS_CLIENT,
                       "ca_certs_file": config.ca_file or None, "sni": config.host}
        if config.ca_pem:
            tls_options["ca_certs_data"] = config.ca_pem
        tls = Tls(**tls_options) if config.protocol != "ldap" else None
        server = Server(config.host, port=config.port, use_ssl=config.protocol == "ldaps",
                        tls=tls, get_info=NONE, connect_timeout=3)
        connection = Connection(server, user=config.bind_dn, password=config.password, read_only=True,
                                auto_referrals=False, auto_range=False, receive_timeout=4,
                                raise_exceptions=True, return_empty_attributes=False)
        if config.protocol == "starttls":
            connection.open()
            if not connection.start_tls():
                raise ValueError("StartTLS failed")
        if not connection.bind():
            raise ValueError("Bind failed")
        mapping = {**default_mapping(config.provider), **config.attribute_map}
        attributes = sorted({value for value in mapping.values() if value})
        if config.provider in AD_PROVIDERS:
            attributes.extend(["msExchRecipientTypeDetails", "userAccountControl"])
        if config.provider == "freeipa":
            attributes.append("nsAccountLock")
        search_filter = config.search_filter or (default_filter(config.provider) if config.revision else PEOPLE_FILTER)
        start = time.monotonic()
        result, seen, cookie = [], set(), None
        for _ in range((MAX_PEOPLE // PAGE_SIZE) + 2):
            if time.monotonic() - start > (75 if config.revision else 12):
                raise ValueError("Directory read deadline")
            if not connection.search(config.base_dn, search_filter, search_scope=SUBTREE,
                                     attributes=attributes, time_limit=4, paged_size=PAGE_SIZE,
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
                return parse_people(result, config.source, config.provider, mapping, web=bool(config.revision))
            if cookie in seen:
                raise ValueError("Repeated directory page")
            seen.add(cookie)
        raise ValueError("Incomplete directory result")
    except DirectoryError:
        raise
    except Exception:
        raise DirectoryError("Не удалось полностью прочитать каталог. Проверьте протокол, сертификат, параметры поиска и учётную запись.") from None
    finally:
        if connection is not None:
            try:
                connection.unbind()
            except Exception:
                pass
