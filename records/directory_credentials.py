"""Authenticated encryption of service-account secrets using a purpose-separated key."""
import base64
import hashlib
import hmac

from django.conf import settings

from records.ad_client import DirectoryError


def cipher(secret=None):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise DirectoryError("В runtime отсутствует криптографический модуль. Сохранение пароля недоступно.") from None
    # DJANGO_SECRET_KEY is a required high-entropy deployment secret and is
    # already available to web and maintenance. Never persist the derived key.
    secret = (secret or settings.SECRET_KEY).encode("utf-8")
    key = hmac.new(secret, b"mice/directory/password/v1", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_password(password):
    if not password or len(password.encode("utf-8")) > 4096:
        raise DirectoryError("Проверьте длину пароля служебной учётной записи.")
    return cipher().encrypt(password.encode("utf-8")).decode("ascii")


def decrypt_password(value):
    backend = cipher()
    from cryptography.fernet import InvalidToken
    for candidate in [backend, *(cipher(key) for key in settings.SECRET_KEY_FALLBACKS)]:
        try:
            return candidate.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError):
            continue
    raise DirectoryError("Не удалось расшифровать пароль. Введите его заново.") from None
