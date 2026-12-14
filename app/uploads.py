"""Bounded in-memory ZIP import; archive paths are never written to disk."""
import io
import stat
import zipfile
from pathlib import PurePosixPath


ARCHIVE_ERRORS = {
    "archive_size": "Размер ZIP превышает лимит",
    "invalid_zip": "Некорректный или повреждённый ZIP",
    "member_count": "Превышено количество объектов ZIP",
    "unsafe_path": "Небезопасный путь или ссылка в ZIP",
    "duplicate_member": "Повторяющееся имя файла в ZIP",
    "expansion_limit": "Превышен общий лимит распаковки или коэффициент сжатия",
    "empty_archive": "ZIP не содержит файлов",
}
MEMBER_ERRORS = {
    "unsupported_format": "Разрешены только EML и MSG",
    "encrypted_member": "Файл зашифрован",
    "message_size": "Размер письма превышает лимит",
    "empty_file": "Пустой файл",
}


def inspect_archive(data, name, *, limits=None):
    """Return bounded valid members plus individual refusals.

    Structural, aggregate and security checks remain archive-wide and happen
    before decompression. No partial acceptance of an unsafe archive.
    """
    if limits is None:
        from app.config import settings
        limits = settings()

    def fatal(code):
        return {"members": [], "rejected": [], "archive_error": code}

    if len(data) > limits.max_message_bytes:
        return fatal("archive_size")
    try:
        if not zipfile.is_zipfile(io.BytesIO(data)):
            return fatal("invalid_zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > limits.max_objects:
                return fatal("member_count")
            total, seen, plan, rejected = 0, set(), [], []
            for info in members:
                path = PurePosixPath(info.filename)
                if (not info.filename or len(info.filename) > 1024 or path.is_absolute()
                        or ".." in path.parts or "\\" in info.filename or ":" in info.filename
                        or stat.S_ISLNK(info.external_attr >> 16)):
                    return fatal("unsafe_path")
                if info.is_dir():
                    continue
                if info.filename in seen:
                    return fatal("duplicate_member")
                seen.add(info.filename)
                total += info.file_size
                # Count even rejected entries against the archive budget.
                if (total > limits.max_expanded_bytes
                        or info.file_size > max(info.compress_size, 1) * 200):
                    return fatal("expansion_limit")
                reason = (
                    "encrypted_member" if info.flag_bits & 1 else
                    "unsupported_format" if path.suffix.lower() not in {".eml", ".msg"} else
                    "message_size" if info.file_size > limits.max_message_bytes else
                    "empty_file" if info.file_size == 0 else ""
                )
                if reason:
                    rejected.append({"name": info.filename, "size": info.file_size, "reason": reason})
                else:
                    plan.append(info)
            if not seen:
                return fatal("empty_archive")
            result = []
            for info in plan:
                with archive.open(info) as stream:
                    payload = stream.read(limits.max_message_bytes + 1)
                if len(payload) != info.file_size:
                    return fatal("invalid_zip")
                result.append((info.filename, payload))
            return {"members": result, "rejected": rejected, "archive_error": ""}
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError):
        return fatal("invalid_zip")


def upload_members(data, name, *, limits=None):
    """Legacy strict API. Only the new operation opts into member refusals."""
    if limits is None:
        from app.config import settings
        limits = settings()
    if len(data) > limits.max_message_bytes:
        raise ValueError("Upload size limit")
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return [(name, data)]
    result = inspect_archive(data, name, limits=limits)
    if result["archive_error"]:
        raise ValueError(ARCHIVE_ERRORS[result["archive_error"]])
    if result["rejected"]:
        raise ValueError(MEMBER_ERRORS[result["rejected"][0]["reason"]])
    if not result["members"]:
        raise ValueError("Empty archive")
    return result["members"]
