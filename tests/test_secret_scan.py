"""Synthetic credentials only; exercise the real offline Python API."""
import socket

import pytest

from app.secret_scan import scan


@pytest.mark.parametrize('payload,kind', [
    (b'password = "Zq9!mK7rTs84"', 'Secret Keyword'),
    (b'api_key = "synthetic-AbC123456789XYZabcdefgh987654321"', 'Secret Keyword'),
    (b'token = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"', 'GitHub Token'),
    (b'-----BEGIN RSA PRIVATE KEY-----\nU3ludGhldGljVGVzdE9ubHk=\n-----END RSA PRIVATE KEY-----', 'Private Key'),
])
def test_supported_secrets_are_offline_and_keep_mice_schema(monkeypatch, payload, kind):
    def forbidden(*args, **kwargs):
        raise AssertionError('Network/verification must never be attempted')

    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    # Also intercept plugin-specific verification, even before socket creation.
    from detect_secrets.core.plugins.util import get_mapping_from_secret_type_to_class
    for plugin in get_mapping_from_secret_type_to_class().values():
        monkeypatch.setattr(plugin, 'verify', forbidden)
    result = scan(payload)
    assert result['status'] == 'OK'
    assert kind in {item['detector_rule'] for item in result['findings']}
    for item in result['findings']:
        assert item['category'] == 'SECRET' and item['rule_id'] == 'secret'
        assert item['source'] == 'detect-secrets' and item['risk'] == 90
        assert item['status'] == 'ANALYZED' and len(item['excerpt']) <= 500
        assert {'reason', 'confidence', 'start', 'end', 'version'} <= item.keys()


def test_clean_empty_binary_and_untrusted_allowlist():
    for payload in (b'', b'Annual financial meeting agenda', b'\xff\xfe\x00'):
        assert scan(payload) == {'status': 'OK', 'findings': []}
    assert scan(b'password = "Zq9!mK7rTs84" # pragma: allowlist secret')['findings']


def test_helper_gateway_is_preserved(monkeypatch):
    from app import analysis_ipc
    calls = []
    monkeypatch.setattr(analysis_ipc, 'helper_gateway', lambda *args: calls.append(args) or {'status': 'OK', 'findings': []})
    scan(b'payload')
    assert calls == [('secrets', b'payload')]