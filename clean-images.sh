#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$(readlink -f "$0")")"

declare -A KEEP
REMOVE=()

# Защита восьми стабильных баз
SEEDS=$(python3 -c '
import json
for row in json.load(open(".ml-performance/stable-seeds.json")):
    print(row["seed"])
')

for ID in $SEEDS; do
    docker image inspect "$ID" >/dev/null
    KEEP["$ID"]=1
done

# Защита образов всех контейнеров
CONTAINERS=$(docker ps -aq)

for CID in $CONTAINERS; do
    ID=$(docker inspect "$CID" --format '{{.Image}}')
    KEEP["$ID"]=1
done

# Защита образов действующего Compose
IMAGES=$(docker compose --profile '*' config --images | sort -u)

for IMG in $IMAGES; do
    ID=$(docker image inspect "$IMG" --format '{{.Id}}')
    KEEP["$ID"]=1
done

# Защита всех seed-образов
SEED_IDS=$(docker images --no-trunc \
    --format '{{.Repository}} {{.ID}}' \
    | awk '$1 ~ /^mice-offline-seed\// {print $2}')

for ID in $SEED_IDS; do
    KEEP["$ID"]=1
done

# Поиск устаревших прикладных образов
ALL=$(docker images --format '{{.Repository}}:{{.Tag}}')

for IMG in $ALL; do
    case "$IMG" in
        mice-runtime:*|mice-nginx:*|mice-parser:*|\
        mice-ocr:*|mice-surya:*|mice-semantic:*|\
        mice-neural:*|mice-training:*)

            ID=$(docker image inspect "$IMG" --format '{{.Id}}')

            if [[ -z "${KEEP[$ID]+yes}" ]]; then
                REMOVE+=("$IMG")
            fi
            ;;
    esac
done

if [[ ${#REMOVE[@]} -eq 0 ]]; then
    echo "Устаревших образов нет."
    exit 0
fi

echo "Будут удалены:"
printf '  %s\n' "${REMOVE[@]}"

echo "Количество тегов: ${#REMOVE[@]}"
read -r -p "Удалить перечисленные образы? [y/N]: " ANSWER

if [[ "$ANSWER" != "y" && "$ANSWER" != "Y" ]]; then
    echo "Отменено."
    exit 0
fi

for IMG in "${REMOVE[@]}"; do
    docker image rm "$IMG"
done

echo "Очистка завершена."
docker system df
