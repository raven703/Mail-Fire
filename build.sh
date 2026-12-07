#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$(readlink -f "$0")")"

MANIFEST=".ml-performance/stable-seeds.json"
REV=$(git rev-parse --short=12 HEAD)

if [[ ! -f "$MANIFEST" ]]; then
    echo "Ошибка: отсутствует манифест стабильных баз."
    exit 1
fi

if [[ $# -gt 0 ]]; then
    COMPONENTS=("$@")
else
    COMPONENTS=(runtime nginx parser ocr surya semantic neural training)
fi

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
