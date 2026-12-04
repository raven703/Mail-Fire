"""Short-lived private uploads; sessions contain only server-generated metadata."""
import hashlib
import os
import secrets
import tempfile
import time
from pathlib import Path

from django.conf import settings

from app.trainer_package import MAX_TOTAL

TTL = 30 * 60


def directory():
    root = Path(getattr(settings, 'MICE_TRAINER_STAGING_DIR',
                        Path(tempfile.gettempdir()) / 'mice-trainer-previews'))
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError('Unsafe Trainer temporary directory')
    return root


def discard(state):
    token = state.get('token', '') if isinstance(state, dict) else ''
    if len(token) == 64 and all(c in '0123456789abcdef' for c in token):
        (directory() / token).unlink(missing_ok=True)


def stage(uploaded, actor):
    root = directory()
    now = time.time()
    for path in root.iterdir():
        if path.is_file() and path.stat().st_mtime < now - TTL:
            path.unlink(missing_ok=True)
    token = secrets.token_hex(32)
    path = root / token
    checksum = hashlib.sha256()
    size = 0
    try:
        with path.open('xb') as stream:
            path.chmod(0o600)
            for chunk in uploaded.chunks():
                size += len(chunk)
                if size > MAX_TOTAL:
                    raise ValueError('Выберите ZIP допустимого размера (до 2 ГиБ)')
                checksum.update(chunk)
                stream.write(chunk)
        return {'token': token, 'sha256': checksum.hexdigest(), 'actor': str(actor), 'created': now}
    except Exception:
        path.unlink(missing_ok=True)
        raise


def open_staged(state, actor, token):
    if (not isinstance(state, dict) or state.get('actor') != str(actor)
            or not token
            or not secrets.compare_digest(state.get('token', ''), token)
            or time.time() - state.get('created', 0) > TTL):
        raise ValueError('Предпросмотр истёк или недоступен. Выберите ZIP заново.')
    name = state.get('token', '')
    if len(name) != 64 or any(c not in '0123456789abcdef' for c in name):
        raise ValueError('Недопустимый предпросмотр')
    path = directory() / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    stream = os.fdopen(fd, 'rb')
    checksum = hashlib.sha256()
    try:
        if os.fstat(fd).st_size > MAX_TOTAL:
            raise ValueError('Пакет превышает допустимый размер')
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(chunk)
        if checksum.hexdigest() != state['sha256']:
            raise ValueError('Сохранённый пакет изменён. Выберите ZIP заново.')
        stream.seek(0)
        return stream
    except Exception:
        stream.close()
        raise