#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

cd "$(dirname "$(readlink -f "$0")")"

REV=$(git rev-parse --short=12 HEAD)
MANIFEST=".ml-performance/main-build-$REV/images.json"
BUILD_REV="$REV"
BACKUP="$HOME/mice-backups/deploy-$(date +%Y%m%d-%H%M%S)"

exec 9>.ml-performance/deploy.lock
flock -n 9 || {
    echo "Другое развёртывание уже выполняется."
    exit 1
}

ASSUME_YES=1
SELECTED=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --yes|-y) ASSUME_YES=1; shift ;;
        --services)
            shift
            while [[ $# -gt 0 && "$1" != -* ]]; do
                SELECTED+=("$1"); shift
            done
            if [[ ${#SELECTED[@]} -eq 0 ]]; then
                echo "Укажите сервисы после --services." >&2; exit 2
            fi ;;
        *) echo "Использование: $0 [--yes] [--services web frontend]" >&2; exit 2 ;;
    esac
done

START=$SECONDS
THREAT_SEED="$PWD/data/trained-models/rubert-threat.zip"

apply_threat_seed() {
    if [[ ${#SELECTED[@]} -eq 0 ]]; then
        docker compose --env-file "$BACKUP/candidate.env" \
            run --rm --no-deps -T --pull never --user 0 \
            -v "$PWD/scripts:/release/scripts:ro" -v "$THREAT_SEED:/release/rubert-threat.zip:ro" \
            --entrypoint python web /release/scripts/deployment_database.py "$1" /release/rubert-threat.zip
    fi
}

echo "========================================"
echo "Развёртывание MICE"
echo "Git: $REV"
echo "Версия MICE: $(git show HEAD:VERSION)"
echo "========================================"

# A deployment-script-only commit does not invalidate already built images.
if [[ ! -f "$MANIFEST" ]]; then
    PREVIOUS=$(git rev-parse --short=12 HEAD^)
    if [[ "$(git diff --name-only HEAD^ HEAD)" == "deploy.sh" ]] && \
       [[ -f ".ml-performance/main-build-$PREVIOUS/images.json" ]]; then
        BUILD_REV="$PREVIOUS"
        MANIFEST=".ml-performance/main-build-$BUILD_REV/images.json"
        echo "Используем существующую сборку: $BUILD_REV (изменён только deploy.sh)."
    else
        echo "Нет результатов сборки. Выполни ./build.sh"
        exit 1
    fi
fi

docker compose config --quiet

# Проверяем PostgreSQL
docker compose exec -T db sh -c \
    'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'

mkdir -p "$BACKUP"
cp -a .env "$BACKUP/"
cp -a compose.yaml "$BACKUP/"

if [[ -f compose.override.yaml ]]; then
    cp -a compose.override.yaml "$BACKUP/"
fi

# Сохраняем исходную конфигурацию сервисов
docker compose config --format json > "$BACKUP/before.json"
docker compose ps --status running --services > "$BACKUP/running.txt"

# Подготавливаем новую конфигурацию .env
python3 - "$MANIFEST" "$BACKUP/candidate.env" "$BACKUP/before.json" "${SELECTED[@]}" <<'PY'
import json
import pathlib
import re
import subprocess
import sys

rows = json.load(open(sys.argv[1]))
updates = {}
allowed = {
    "runtime", "nginx", "parser", "ocr",
    "surya", "semantic", "neural", "training"
}

selected = sys.argv[4:]
if selected:
    services = json.load(open(sys.argv[3]))["services"]
    supported = set("parser ocr-parser ocr-surya ocr-surya-gateway neural semantic ml web analysis beat detection extraction ingestion llm maintenance notifications ocr ocr-deep policy publisher smtp directory-import frontend".split())
    invalid = set(selected) - (set(services) & supported)
    if invalid:
        raise SystemExit("Недоступные сервисы: " + ", ".join(sorted(invalid)))
    components = {services[s]["image"].rsplit(":", 1)[0] for s in selected}
    missing = components - {row["tag"].rsplit(":", 1)[0] for row in rows}
    if missing:
        raise SystemExit("Нет сборки для выбранных сервисов: " + ", ".join(sorted(missing)))
    rows = [row for row in rows if row["tag"].rsplit(":", 1)[0] in components]

for row in rows:
    component = row["component"]
    if component not in allowed:
        raise SystemExit("Неизвестный компонент: " + component)

    tag = row["tag"]

    actual = subprocess.check_output(
        ["docker", "image", "inspect", tag,
         "--format", "{{.Id}}"], text=True
    ).strip()

    if actual != row["id"]:
        raise SystemExit("Не совпадает ID образа: " + tag)

    revision = tag.rsplit(":", 1)[1]
    updates[f"MICE_{component.upper()}_REVISION"] = revision

    if component == "runtime":
        updates["MICE_WEB_REVISION"] = revision

lines = pathlib.Path(".env").read_text().splitlines()
result = []
seen = set()

for line in lines:
    match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=", line)

    if match and match[1] in updates:
        key = match[1]
        if key not in seen:
            result.append(f"{key}={updates[key]}")
            seen.add(key)
    else:
        result.append(line)

for key, value in updates.items():
    if key not in seen:
        result.append(f"{key}={value}")

pathlib.Path(sys.argv[2]).write_text(
    "\n".join(result) + "\n"
)
PY

# Проверяем новую конфигурацию до применения
docker compose --env-file "$BACKUP/candidate.env" \
    config --quiet

docker compose --env-file "$BACKUP/candidate.env" \
    config --format json > "$BACKUP/after.json"

# Определяем изменённые работающие сервисы
python3 - "$BACKUP" <<'PY' > "$BACKUP/affected.txt"
import json
import pathlib
import sys
import subprocess

root = pathlib.Path(sys.argv[1])
before = json.loads((root / "before.json").read_text())
after = json.loads((root / "after.json").read_text())
running = (root / "running.txt").read_text().splitlines()

for service in running:
    if service in ("db", "rabbitmq", "converter", "workspace-cache"):
        continue

    old = before["services"][service]
    new = after["services"][service]

    target = subprocess.check_output(
        ["docker", "image", "inspect", new["image"],
         "--format", "{{.Id}}"], text=True
    ).strip()

    containers = subprocess.check_output(
        ["docker", "compose", "ps", "-q", service],
        text=True
    ).splitlines()

    changed = old != new

    for container in containers:
        current = subprocess.check_output(
            ["docker", "inspect", container,
             "--format", "{{.Image}}"], text=True
        ).strip()

        if current != target:
            changed = True

    if changed:
        print(service)
PY

# The visual worker is required even if it was absent in a previous install.
if ! grep -Fxq semantic "$BACKUP/running.txt" && [[ ${#SELECTED[@]} -eq 0 ]]; then
    printf '%s\n' semantic >> "$BACKUP/affected.txt"
fi

if [[ ${#SELECTED[@]} -gt 0 ]]; then
    cp "$BACKUP/affected.txt" "$BACKUP/all-affected.txt"
    : > "$BACKUP/affected.txt"
    for SERVICE in "${SELECTED[@]}"; do
        if ! grep -Fxq "$SERVICE" "$BACKUP/running.txt"; then
            echo "Сервис не запущен: $SERVICE" >&2; exit 1
        fi
        if grep -Fxq "$SERVICE" "$BACKUP/all-affected.txt"; then
            printf '%s\n' "$SERVICE" >> "$BACKUP/affected.txt"
        fi
    done
    echo "Частичное обновление. Другие сервисы с изменённой конфигурацией/образом:"
    grep -Fxv -f "$BACKUP/affected.txt" "$BACKUP/all-affected.txt" || true
    echo "Они останутся на прежних образах до обычного ./deploy.sh."
fi
mapfile -t SERVICES < "$BACKUP/affected.txt"

# Проверяем миграции новым Runtime даже при отсутствии изменённых образов.
echo "Проверка миграций..."
docker compose --env-file "$BACKUP/candidate.env" \
    run --rm --no-deps -T --pull never \
    --entrypoint python web manage.py migrate --plan \
    | tee "$BACKUP/migration-plan.txt"

NEEDS_MIGRATION=0
if ! grep -Fq "No planned migration operations." "$BACKUP/migration-plan.txt"; then
    NEEDS_MIGRATION=1
fi

if [[ $NEEDS_MIGRATION -eq 1 && ${#SELECTED[@]} -gt 0 ]]; then
    echo "Требуется миграция БД. Частичное развёртывание запрещено; запустите ./deploy.sh." >&2
    exit 1
fi

# Read-only checks must fail while the original application is still running.
docker image inspect redis:7.4.12-alpine3.22 >/dev/null
docker compose --env-file "$BACKUP/candidate.env" \
    run --rm --no-deps -T --pull never \
    --entrypoint python web manage.py check_update_ready
if [[ ${#SELECTED[@]} -eq 0 && ! -f "$THREAT_SEED" ]]; then
    echo "Отсутствуют веса THREAT выпуска: $THREAT_SEED" >&2
    exit 1
fi
apply_threat_seed check-threat-release

if [[ $NEEDS_MIGRATION -eq 0 && ${#SERVICES[@]} -eq 0 ]] && \
   cmp -s .env "$BACKUP/candidate.env"; then
    apply_threat_seed install-threat-release
    [[ ${#SELECTED[@]} -gt 0 && ! " ${SELECTED[*]} " =~ " web " ]] || [[ "$(docker compose exec -T web cat /app/VERSION)" == "$(git show HEAD:VERSION)" ]] || { echo "Версия Web не соответствует VERSION" >&2; exit 1; }
    echo "MICE уже использует актуальные образы."
    if ! docker compose ps --status running --services | grep -Fxq workspace-cache; then
        docker compose up -d --no-deps --no-build --pull never workspace-cache
    fi
    exit 0
fi

# При изменении схемы остановим все ранее работающие прикладные сервисы.
# После миграции их нужно запустить, даже если их образы не изменились.
if [[ $NEEDS_MIGRATION -eq 1 ]]; then
    mapfile -t SERVICES < <(grep -vEx 'db|rabbitmq|converter|workspace-cache|migrate' "$BACKUP/running.txt" || true)
    printf '%s\n' "${SERVICES[@]}" > "$BACKUP/affected.txt"
fi

echo
echo "Будут обновлены/перезапущены:"
printf '  %s\n' "${SERVICES[@]}"
echo "Резервная копия: $BACKUP"
if [[ $NEEDS_MIGRATION -eq 1 ]]; then
    echo "Необходима миграция БД. Прикладные сервисы будут временно остановлены."
    echo "Будет создана полная резервная копия целевой БД."
fi
if [[ $ASSUME_YES -eq 0 ]]; then
    # Readline handles editing UTF-8 input in interactive terminals.
    if ! IFS= read -e -r -p "Продолжить развёртывание? [y/N]: " ANSWER; then
        echo "Развёртывание отменено: не получено подтверждение." >&2
        exit 1
    fi
    ANSWER=$(printf '%s' "$ANSWER" | tr -d '[:space:]')
    case "$ANSWER" in
        y|Y|yes|YES|Yes|д|Д|да|Да|ДА) ;;
        *) echo "Развёртывание отменено: ответ не распознан как подтверждение." >&2; exit 1 ;;
    esac
fi
echo "Развёртывание подтверждено. Применение изменений..."
if ! docker compose ps --status running --services | grep -Fxq workspace-cache; then
    docker compose up -d --no-deps --no-build --pull never workspace-cache
fi

# Не запускаем автоматически старый код после неизвестного результата миграции.
trap 'rc=$?; echo "Ошибка развёртывания: строка $LINENO, код $rc. Резервная копия: $BACKUP. Проверьте состояние сервисов и миграций; автоматический откат БД не выполняется." >&2; exit "$rc"' ERR

if [[ $NEEDS_MIGRATION -eq 1 ]]; then
    echo "Остановка прикладных сервисов..."
    if [[ ${#SERVICES[@]} -gt 0 ]]; then
        docker compose stop -t 60 "${SERVICES[@]}"
    fi
    # Close the race with producers before any DDL. Only this failure path
    # can safely resume the old containers; migration has not started yet.
    if ! docker compose --env-file "$BACKUP/candidate.env" \
        run --rm --no-deps -T --pull never \
        --entrypoint python web manage.py check_update_ready; then
        if [[ ${#SERVICES[@]} -gt 0 ]]; then
            docker compose start "${SERVICES[@]}"
        fi
        echo "Обновление отменено до миграций: завершите задания анализа и повторите." >&2
        exit 1
    fi
    echo "Сохранение БД..."
    docker compose exec -T db sh -c \
        'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
        > "$BACKUP/database.dump"
    test -s "$BACKUP/database.dump"
    docker compose exec -T db pg_restore -l \
        < "$BACKUP/database.dump" > "$BACKUP/database.contents"
    # Read the full archive, not just its table of contents.
    docker compose exec -T db pg_restore -f /dev/null \
        < "$BACKUP/database.dump"
    echo "Резервная копия проверена. Применение миграций..."
    docker compose --env-file "$BACKUP/candidate.env" up \
        --no-deps --no-build --pull never --force-recreate \
        --exit-code-from migrate migrate
    docker compose --env-file "$BACKUP/candidate.env" \
        run --rm --no-deps -T --pull never \
        --entrypoint python web manage.py migrate --check
fi

# Start mandatory workers introduced by the published Compose during a full update.
if [[ ${#SELECTED[@]} -eq 0 ]]; then
    for SERVICE in semantic ocr-deep; do
        if ! grep -Fxq "$SERVICE" "$BACKUP/affected.txt" && ! grep -Fxq "$SERVICE" "$BACKUP/running.txt"; then
            printf '%s\n' "$SERVICE" >> "$BACKUP/affected.txt"
        fi
    done
fi

# Применяем новые ревизии
apply_threat_seed install-threat-release
echo "Обновление ревизий в .env..."
install -m 600 "$BACKUP/candidate.env" .env

docker compose config --quiet

# Пересоздаём только изменённые сервисы
for GROUP in \
    "parser ocr-parser ocr-surya ocr-surya-gateway" \
    "neural semantic ml" \
    "web" \
    "analysis beat detection extraction ingestion llm maintenance notifications ocr ocr-deep policy publisher smtp directory-import" \
    "frontend"
do
    BATCH=()

    for SERVICE in $GROUP; do
        if grep -Fxq "$SERVICE" "$BACKUP/affected.txt"; then
            BATCH+=("$SERVICE")
        fi
    done

    if [[ ${#BATCH[@]} -gt 0 ]]; then
        echo "Обновление: ${BATCH[*]}"

        for SERVICE in "${BATCH[@]}"; do
            docker compose up -d \
                --no-deps --no-build --pull never \
                --wait --wait-timeout 300 "$SERVICE"
        done
    fi
done

# Актуализируем завершённый контейнер миграций, если миграция ещё не выполнялась.
if [[ $NEEDS_MIGRATION -eq 0 && ${#SELECTED[@]} -eq 0 ]]; then
    docker compose up \
        --no-deps --no-build --pull never \
        --exit-code-from migrate migrate
fi

echo "Проверка версии работающего Web..."
EXPECTED_VERSION=$(git show HEAD:VERSION)
ACTUAL_VERSION=$(docker compose exec -T web cat /app/VERSION)
if [[ ( ${#SELECTED[@]} -eq 0 || " ${SELECTED[*]} " == *" web "* ) && "$ACTUAL_VERSION" != "$EXPECTED_VERSION" ]]; then
    echo "Ошибка: Web $ACTUAL_VERSION, ожидалась версия $EXPECTED_VERSION" >&2
    exit 1
fi

echo "Проверка API..."
curl -fsS --retry 10 --retry-delay 3 \
    http://127.0.0.1:8080/api/health

echo
docker compose ps -a

echo
echo "========================================"
echo "Развёртывание завершено."
echo "Время: $((SECONDS-START)) секунд."
echo "Резервная копия: $BACKUP"
echo "========================================"
