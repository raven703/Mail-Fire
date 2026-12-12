import pytest

from app import model_limits


def test_default_model_limit(monkeypatch):
    monkeypatch.delenv("MICE_MAX_MODEL_SIZE_MIB", raising=False)
    assert model_limits.artifact_limit() == 768 * 1024 * 1024


@pytest.mark.parametrize("value", ["0", "-1", "897", "2048", "invalid"])
def test_invalid_model_limit(monkeypatch, value):
    monkeypatch.setenv("MICE_MAX_MODEL_SIZE_MIB", value)
    with pytest.raises(ValueError):
        model_limits.artifact_limit()


def test_configured_model_limit(monkeypatch):
    monkeypatch.setenv("MICE_MAX_MODEL_SIZE_MIB", "800")
    assert model_limits.artifact_limit() == 800 * 1024 * 1024
