"""Installer regression: management healthchecks must not write worker metrics."""
import re
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_rc2_management_healthcheck_isolation():
    script = (ROOT / "scripts/install_detection_rc2.sh").read_text()
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)
    overlay = re.search(r"""cat > "\$ROOT/rc2\.management\.compose\.yaml" <<'EOF'\n(.*?)\nEOF""", script, re.S)
    assert overlay is not None
    assert overlay.group(1) == "services:\n  neural:\n    healthcheck:\n      disable: true"
    assert 'MANAGEMENT_DC=("${DC[@]}" -f "$ROOT/rc2.management.compose.yaml")' in script
    assert 'RUN=("${MANAGEMENT_DC[@]}" run --rm --no-deps --user "$(id -u):$(id -g)"' in script
    stop = script.index('"${DC[@]}" stop web')
    cleanup = script.index('"${MANAGEMENT_DC[@]}" run --rm --no-deps --user 0 neural rm -f /mice-metrics/samples/neural')
    start = script.index('"${DC[@]}" up -d --wait --wait-timeout 300')
    assert stop < cleanup < start
    assert """printf '%q ' "${DC[@]}" >> "$ROOT/start.sh" """ .strip() in script
    assert '"${RUN[@]}" verify_detection_rc2 /handoff/detection-settings.json --smoke' in script
