from app.sandbox import call


def test_network_denied_and_secrets_removed(monkeypatch):
    from app.config import settings

    settings()
    monkeypatch.setenv("DATABASE_URL", "secret-must-not-escape")
    result = call("probe", b"")
    assert result["network_denied"] and result["database_secret"] is None


def test_real_sandbox_mail_and_extraction():
    from test_core import synthetic_mail

    parsed = call("mail", synthetic_mail(100))
    assert len(parsed["recipients"]) == 100
    assert isinstance(parsed["attachments"][0][2], bytes)
    assert call("extract", b"synthetic", "test.txt")["text"] == "synthetic"


def _landlock_lib(monkeypatch, results):
    import ctypes
    from app import analysis_isolation

    calls = []
    class Fake:
        def __init__(self):
            def syscall(number, *args):
                calls.append(number.value)
                value = next(results)
                if isinstance(value, OSError):
                    ctypes.set_errno(value.errno)
                    return -1
                return value
            self.syscall = syscall
            self.prctl = lambda *args: 0

    monkeypatch.setattr(analysis_isolation.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(analysis_isolation.ctypes, "CDLL", lambda *a, **k: Fake())
    return calls


def test_landlock_fallback_only_for_unavailable_abi(monkeypatch, tmp_path):
    import errno
    import pytest
    from app import analysis_isolation as isolation

    for result in (OSError(errno.ENOSYS, ""), OSError(errno.EOPNOTSUPP, ""), 2):
        monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "true")
        calls = _landlock_lib(monkeypatch, iter([result]))
        with pytest.warns(RuntimeWarning, match="reduced isolation"):
            assert isolation.confine(str(tmp_path)) is False
        assert calls == [isolation.CREATE]
        monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "false")
        _landlock_lib(monkeypatch, iter([result]))
        with pytest.raises(RuntimeError, match="Landlock unavailable"):
            isolation.confine(str(tmp_path))


def test_landlock_fallback_does_not_skip_supported_kernel(monkeypatch, tmp_path):
    import errno
    import pytest
    from app import analysis_isolation as isolation

    monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "true")
    calls = _landlock_lib(monkeypatch, iter([3, OSError(errno.EINVAL, "")]))
    with pytest.raises(OSError) as exc:
        isolation.confine(str(tmp_path))
    assert exc.value.errno == errno.EINVAL
    assert calls == [isolation.CREATE, isolation.CREATE]


def test_landlock_unknown_probe_error_fails_closed(monkeypatch, tmp_path):
    import errno
    import pytest
    from app import analysis_isolation as isolation

    monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "true")
    _landlock_lib(monkeypatch, iter([OSError(errno.EPERM, "")]))
    with pytest.raises(OSError):
        isolation.confine(str(tmp_path))


def test_landlock_invalid_setting_fails_closed(monkeypatch, tmp_path):
    import pytest
    from app import analysis_isolation

    monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "typo")
    with pytest.raises(ValueError, match="must be true or false"):
        analysis_isolation.confine(str(tmp_path))


def test_compatibility_helper_preserves_json_and_network_denial(monkeypatch):
    from app.sandbox import local_call

    monkeypatch.setenv("MICE_LANDLOCK_ALLOW_FALLBACK", "true")
    monkeypatch.setenv("DATABASE_URL", "must-not-escape")
    result = local_call("probe", b"", isolated=True)
    assert result["network_denied"] is True
    assert result["database_secret"] is None
    assert type(result["landlock_active"]) is bool
