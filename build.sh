#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$(readlink -f "$0")")"

# Release builds are allowed only from the current published main.
if [[ "$(git symbolic-ref --quiet --short HEAD)" != main ]]; then
    echo "Ошибка: сборка разрешена только из main." >&2
    exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
    echo "Ошибка: есть рабочее дерево содержит незакоммиченные изменения." >&2
    git status --short
    exit 1
fi
git fetch origin main
if [[ "$(git rev-parse HEAD)" != "$(git rev-parse FETCH_HEAD)" ]]; then
    echo "Ошибка: HEAD не совпадает с GitHub main. Сначала синхронизируйте код." >&2
    exit 1
fi
echo "Версия MICE: $(git show HEAD:VERSION)"

# Optional Redis is transferred as an existing image, never rebuilt or pulled.
python3 - <<'PY'
import json
from pathlib import Path
import subprocess
from scripts.deployment_bundle import compose
base = compose(Path.cwd(), 'mice-build-check')
if 'compose.workspace-cache.yaml' in ' '.join(map(str, base)):
    config = json.loads(subprocess.check_output([*map(str, base), 'config', '--format', 'json']))
    subprocess.run(['docker', 'image', 'inspect', config['services']['workspace-cache']['image']],
                   check=True, stdout=subprocess.DEVNULL)
PY

MANIFEST=".ml-performance/stable-seeds.json"
REV=$(git rev-parse --short=12 HEAD)

if [[ $# -gt 0 ]]; then
    COMPONENTS=("$@")
else
    COMPONENTS=(runtime nginx parser ocr surya semantic neural training)
fi

# Recover only from explicitly designated local dependency seeds.
# Reuse the same provenance and layer/lock checks as the offline builder.
python3 - "$MANIFEST" "${COMPONENTS[@]}" <<'PY'
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts import build_offline_images as builder

path = Path(sys.argv[1])
requested = list(dict.fromkeys(sys.argv[2:]))
unknown = set(requested) - set(builder.COMPONENTS)
if unknown:
    sys.exit("Неизвестные компоненты: " + ", ".join(sorted(unknown)))

try:
    rows = json.loads(path.read_text()) if path.exists() else []
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or row.get("component") not in builder.COMPONENTS
            or not isinstance(row.get("seed"), str)
            or not builder.IMAGE_ID.fullmatch(row["seed"]) for row in rows):
        raise ValueError("Некорректный манифест стабильных баз: " + str(path))
    known = {row["component"]: row for row in rows}
    if len(known) != len(rows):
        raise ValueError("Повторяющиеся компоненты в манифесте: " + str(path))
    missing = [component for component in requested if component not in known]
    if missing:
        print("Восстановление манифеста стабильных баз...", flush=True)
        catalog = {row["image"]: row["id"] for row in json.loads(
            (builder.ROOT / "docs/security-ubuntu26-images.json").read_text())}
        revision = builder.output("git", "rev-parse", "HEAD")
        # Existing pinned IDs are never silently replaced.
        for component in missing:
            problems = []
            for tag in ("protected", "verified-layer-prefix"):
                reference = "mice-offline-seed/{}:{}".format(component, tag)
                try:
                    seed = builder.inspect_image(reference)
                    builder.validate_seed(component, seed,
                                          builder.pr50_seed(component, catalog), revision)
                    if seed.get("Os") != "linux" or seed.get("Architecture") != "amd64":
                        raise ValueError("Требуется linux/amd64")
                except (ValueError, subprocess.CalledProcessError) as error:
                    problems.append("{}: {}".format(reference, error))
                    continue
                rows.append({"component": component, "seed": seed["Id"]})
                print("  {}: OK ({})".format(component, reference), flush=True)
                break
            else:
                raise ValueError("Нет проверенной локальной базы для {}:\n{}".format(
                    component, "\n".join(problems)))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=str(path.parent),
                                             prefix=".stable-seeds-", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(rows, stream, indent=2)
                stream.write("\n")
            os.replace(str(temporary), str(path))
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        print("Манифест сохранён: " + str(path), flush=True)
except (ValueError, OSError, KeyError) as error:
    sys.exit("Ошибка: " + str(error))
PY

BASES=()

echo "Ревизия: $REV"
echo "Проверка стабильных баз..."

for C in "${COMPONENTS[@]}"; do
    ID=$(python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    rows = json.load(f)
print(next(row["seed"] for row in rows
           if row["component"] == sys.argv[2]))
' "$MANIFEST" "$C")

    docker image inspect "$ID" >/dev/null

    BASES+=(--base "$C=$ID")
    echo "  $C: OK"
done

START=$SECONDS

python3 scripts/build_offline_images.py \
    --output ".ml-performance/main-build-$REV" \
    --components "${COMPONENTS[@]}" \
    "${BASES[@]}"

echo
echo "Сборка завершена за $((SECONDS-START)) секунд."
echo "Ревизия: $REV"
echo "Манифест: .ml-performance/main-build-$REV/images.json"
