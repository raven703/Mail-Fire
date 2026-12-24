"""Offline detect-secrets Python API adapter; sandbox owns resource/deadline limits."""

import tempfile
from pathlib import Path
from threading import RLock

_settings_lock = RLock()


def scan(data):
    from app.analysis_ipc import helper_gateway
    if helper_gateway is not None:
        return helper_gateway('secrets', data)

    from detect_secrets import SecretsCollection
    from detect_secrets.settings import default_settings
    from app.advanced_detectors import finding

    # Settings are process-global. Never load an untrusted config or baseline.
    with _settings_lock, default_settings() as settings:
        settings.disable_filters(
            'detect_secrets.filters.common.is_ignored_due_to_verification_policies',
            # Mail cannot suppress findings with an allowlist comment.
            'detect_secrets.filters.allowlist.is_line_allowlisted',
        )
        with tempfile.TemporaryDirectory(prefix='mice-secrets-') as directory:
            path = Path(directory) / 'content.txt'
            path.write_text(data.decode('utf-8', errors='replace'), encoding='utf-8')
            secrets = SecretsCollection()
            secrets.scan_file(str(path))
            rows = sorted((secret for _, secret in secrets),
                          key=lambda secret: (secret.line_number, secret.type, secret.secret_hash))
            return {
                'status': 'OK',
                'findings': [
                    finding('SECRET', 'detect-secrets', secret.secret_value or '', 90,
                            'Potential secret: ' + secret.type, detector_rule=secret.type)
                    for secret in rows
                ],
            }


def scan_batch(data):
    """Isolated helper. Each member still gets its own file and detector state."""
    if len(data) > 2 * 1024**2:
        raise ValueError("Secret batch limit")
    offset, results = 0, []
    while offset < len(data):
        if len(results) >= 16 or len(data) - offset < 4:
            raise ValueError("Secret batch framing")
        size = int.from_bytes(data[offset:offset+4], "big")
        offset += 4
        if size > len(data) - offset:
            raise ValueError("Secret member limit")
        results.append(scan(data[offset:offset+size]))
        offset += size
    return {"results": results}
