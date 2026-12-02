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


def test_landlock_explicit_compatibility_opt_out(monkeypatch, tmp_path):
    import pytest
    from app import analysis_isolation

    monkeypatch.setenv("MICE_LANDLOCK_ENABLED", "false")
    def unexpected(*args, **kwargs):
        pytest.fail("Landlock syscall attempted in explicit compatibility mode")
    monkeypatch.setattr(analysis_isolation.ctypes, "CDLL", unexpected)
    with pytest.warns(RuntimeWarning, match="Landlock explicitly disabled"):
        analysis_isolation.confine(str(tmp_path))


def test_landlock_default_remains_fail_closed(monkeypatch, tmp_path):
    import pytest
    from app import analysis_isolation

    monkeypatch.delenv("MICE_LANDLOCK_ENABLED", raising=False)
    monkeypatch.setattr(analysis_isolation.platform, "machine", lambda: "unsupported")
    with pytest.raises(RuntimeError, match="Unsupported Landlock architecture"):
        analysis_isolation.confine(str(tmp_path))


def test_landlock_invalid_setting_fails_closed(monkeypatch, tmp_path):
    import pytest
    from app import analysis_isolation

    monkeypatch.setenv("MICE_LANDLOCK_ENABLED", "typo")
    with pytest.raises(ValueError, match="must be true or false"):
        analysis_isolation.confine(str(tmp_path))


def test_compatibility_helper_preserves_json_and_network_denial(monkeypatch):
    from app.sandbox import local_call

    monkeypatch.setenv("MICE_LANDLOCK_ENABLED", "false")
    monkeypatch.setenv("DATABASE_URL", "must-not-escape")
    result = local_call("probe", b"", isolated=True)
    assert result["network_denied"] is True
    assert result["database_secret"] is None
