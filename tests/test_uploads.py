import io
import zipfile

import pytest

from app.uploads import upload_members


def archive(name, value):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, value)
    return stream.getvalue()


def test_zip_mail():
    from test_core import synthetic_mail

    data = synthetic_mail()
    assert upload_members(archive("nested/message.eml", data), "test.zip") == [("nested/message.eml", data)]


@pytest.mark.parametrize(
    "name", ["../escape.eml", "/absolute.eml", "C:\\mail.eml", "script.py", "nested.zip"]
)
def test_unsafe_zip(name):
    with pytest.raises(ValueError):
        upload_members(archive(name, b"test"), "test.zip")


def test_zip_bomb():
    with pytest.raises(ValueError):
        upload_members(archive("bomb.eml", b"a" * 1000000), "test.zip")


def test_partial_zip_keeps_safe_members_and_reports_individual_refusals():
    from types import SimpleNamespace
    from app.uploads import inspect_archive
    limits = SimpleNamespace(max_message_bytes=1500, max_objects=10, max_expanded_bytes=10000)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("first.eml", b"mail")
        z.writestr("large.eml", bytes(range(256))*16)
        z.writestr("empty.msg", b"")
        z.writestr("notes.txt", b"not mail")
        z.writestr("last.msg", b"last")
    report = inspect_archive(stream.getvalue(), "test.zip", limits=limits)
    assert report["archive_error"] == ""
    assert report["members"] == [("first.eml", b"mail"), ("last.msg", b"last")]
    assert {row["name"]: row["reason"] for row in report["rejected"]} == {
        "large.eml": "message_size", "empty.msg": "empty_file", "notes.txt": "unsupported_format"}
    with pytest.raises(ValueError):
        upload_members(stream.getvalue(), "test.zip", limits=limits)


@pytest.mark.parametrize("name,value,reason", [
    ("../escape.eml", b"x", "unsafe_path"),
    ("bomb.eml", b"a"*1000000, "expansion_limit"),
])
def test_partial_zip_rejects_whole_unsafe_archive(name, value, reason):
    from app.uploads import inspect_archive
    from types import SimpleNamespace
    limits = SimpleNamespace(max_message_bytes=10000, max_objects=10, max_expanded_bytes=2000000)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("valid.eml", b"mail")
        z.writestr(name, value)
    result = inspect_archive(stream.getvalue(), "test.zip", limits=limits)
    assert result == {"members": [], "rejected": [], "archive_error": reason}
