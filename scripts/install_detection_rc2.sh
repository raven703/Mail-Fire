#!/usr/bin/env bash
# Run with the existing deployment's environment loaded; never print secrets.
set -Eeuo pipefail
umask 077
trap 'echo "RC2 installation FAILED at line $LINENO; inspect backups and logs. No success declared." >&2' ERR
TAG=mice-detection-20261129-rc2
BASE="https://github.com/raven703/Mail-Fire/releases/download/$TAG"
ROOT="${MICE_RC2_DIRECTORY:-$PWD/mice-rc2}"
ENV_FILE="${MICE_ENV_FILE:-$PWD/.env}"
# Current installation path reuses all accepted local images. The historical
# RC2 release downloader below is available only through explicit opt-in.
if [[ "${MICE_INSTALL_LEGACY_RC2:-false}" != true ]]; then
    SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    docker compose --env-file "$ENV_FILE" -f "$SOURCE/compose.yaml" config --quiet
    docker compose --env-file "$ENV_FILE" -f "$SOURCE/compose.yaml" config --images | sort -u |
        while IFS= read -r image; do docker image inspect "$image" >/dev/null; done
    exec docker compose --env-file "$ENV_FILE" -f "$SOURCE/compose.yaml" up --no-build --pull never -d --wait --wait-timeout 300
fi
test -f "$ENV_FILE" || { echo 'Set MICE_ENV_FILE to the existing deployment secrets file' >&2; exit 1; }
ENV_FILE="$(realpath "$ENV_FILE")"
mkdir -p "$ROOT"
ROOT="$(realpath "$ROOT")"
exec 9>"$ROOT/.install.lock"
flock -n 9 || { echo 'Another installation is running' >&2; exit 1; }
mkdir -p "$ROOT/assets"
cd "$ROOT/assets"
for name in SHA256SUMS SOURCE-REVISION.txt detection-settings.json model-manifest.json HANDOFF.md models.zip install_detection_rc2.sh; do
    curl --fail --location --retry 3 --output "$name.part" "$BASE/$name"
    mv "$name.part" "$name"
done
sha256sum --check SHA256SUMS
REV="$(cat SOURCE-REVISION.txt)"
[[ "$REV" =~ ^[0-9a-f]{40}$ ]]
if ! test -d "$ROOT/source/.git"; then
    umask 022
    git clone https://github.com/raven703/Mail-Fire.git "$ROOT/source"
    umask 077
fi
test -z "$(git -C "$ROOT/source" status --porcelain)" || { echo 'Source directory has local changes' >&2; exit 1; }
git -C "$ROOT/source" fetch origin "refs/tags/$TAG:refs/tags/$TAG"
test "$(git -C "$ROOT/source" rev-parse "$TAG^{commit}")" = "$REV"
umask 022
git -C "$ROOT/source" checkout --detach "$REV"
umask 077
cd "$ROOT/source"
# Optional Horizon must never prevent selected embedded neural models starting.
mkdir -p "$ROOT/optional-models/horizon"
cat > "$ROOT/rc2.compose.yaml" <<EOF
services:
  neural:
    volumes:
      - type: bind
        source: $ROOT/optional-models/horizon
        target: /opt/horizon
        read_only: true
EOF
export MICE_ML_INFERENCE_ENABLED=true
export MICE_HORIZON_INFERENCE_ENABLED=false
export MICE_LLM_INFERENCE_ENABLED=false
export MICE_SEMANTIC_INFERENCE_ENABLED=false
export MICE_NEURAL_MODELS_DIR="${MICE_NEURAL_MODELS_DIR:-$ROOT/optional-models}"
DC=(docker compose --project-name "${MICE_COMPOSE_PROJECT:-mice}" --project-directory "$ROOT/source" --env-file "$ENV_FILE" -f "$ROOT/source/compose.yaml" -f "$ROOT/rc2.compose.yaml" --profile neural-inference)
"${DC[@]}" config --quiet
BACKUP="$ROOT/backups/$(date -u +%Y%m%dT%H%M%SZ)-$$"
mkdir -p "$BACKUP"
# Back up an existing DB BEFORE migration or configuration changes. A missing DB
# service is a fresh install only when its data volume does not already exist.
DB_ID="$("${DC[@]}" ps --all --quiet db)"
if test -n "$DB_ID"; then
    "${DC[@]}" start db
    for i in $(seq 1 60); do
        "${DC[@]}" exec -T db pg_isready -U mice -d mice >/dev/null && break
        sleep 2
    done
    "${DC[@]}" exec -T db pg_dump -U mice -d mice --format=custom > "$BACKUP/database.dump"
    test -s "$BACKUP/database.dump"
else
    if docker volume inspect "${MICE_COMPOSE_PROJECT:-mice}_postgres" >/dev/null 2>&1; then
        echo 'Existing DB volume without service; restore/start original Compose deployment first' >&2
        exit 1
    fi
    echo 'Fresh install: no preexisting database' > "$BACKUP/FRESH-INSTALL"
fi
"${DC[@]}" config --images | sort -u | while IFS= read -r image; do docker image inspect "$image" >/dev/null; done
# Quiesce native writers before applying a managed upgrade; never delete volumes.
"${DC[@]}" stop web publisher beat ingestion analysis extraction ocr detection policy notifications maintenance neural
"${DC[@]}" up --no-build --pull never -d --wait db rabbitmq
"${DC[@]}" run --pull never --no-build --rm migrate python manage.py migrate --noinput
# One-off management containers run as the host UID to read/write private
# handoff files. Their inherited neural healthcheck must not write the shared
# sticky-directory sample owned by the long-running mice user.
cat > "$ROOT/rc2.management.compose.yaml" <<'EOF'
services:
  neural:
    healthcheck:
      disable: true
EOF
MANAGEMENT_DC=("${DC[@]}" -f "$ROOT/rc2.management.compose.yaml")
"${MANAGEMENT_DC[@]}" config --quiet
# The normal neural service is stopped above. Remove only its stale sample
# (e.g. left by a previous installer), never change directory permissions.
"${MANAGEMENT_DC[@]}" run --pull never --no-build --rm --no-deps --user 0 neural rm -f /mice-metrics/samples/neural
RUN=("${MANAGEMENT_DC[@]}" run --pull never --no-build --rm --no-deps --user "$(id -u):$(id -g)" -v "$ROOT/assets:/handoff:ro" -v "$BACKUP:/backup" neural python manage.py)
"${RUN[@]}" detection_settings export /backup/detection-before.json
"${RUN[@]}" detection_settings import /handoff/detection-settings.json --stage-categories --commit
"${RUN[@]}" import_trainer_model /handoff/models.zip --trust-local-artifact --idempotent --commit
"${RUN[@]}" detection_settings import /handoff/detection-settings.json --overwrite --commit
"${RUN[@]}" initialize_mice
"${RUN[@]}" verify_detection_rc2 /handoff/detection-settings.json
SERVICES=(parser ocr-parser converter db rabbitmq publisher web frontend beat ingestion analysis extraction ocr detection policy notifications maintenance neural)
"${DC[@]}" up --no-build --pull never -d --wait --wait-timeout 300 "${SERVICES[@]}"
"${RUN[@]}" verify_detection_rc2 /handoff/detection-settings.json --smoke
# Persist exact flags and Compose invocation for restarts without sourcing secrets.
printf '#!/usr/bin/env bash\nset -euo pipefail\nexport MICE_ML_INFERENCE_ENABLED=true MICE_HORIZON_INFERENCE_ENABLED=false MICE_LLM_INFERENCE_ENABLED=false MICE_SEMANTIC_INFERENCE_ENABLED=false\n' > "$ROOT/start.sh"
printf 'export MICE_NEURAL_MODELS_DIR=%q\n' "$MICE_NEURAL_MODELS_DIR" >> "$ROOT/start.sh"
printf '%q ' "${DC[@]}" >> "$ROOT/start.sh"
printf 'up --no-build --pull never -d --wait ' >> "$ROOT/start.sh"
printf '%q ' "${SERVICES[@]}" >> "$ROOT/start.sh"
printf '\n' >> "$ROOT/start.sh"
chmod 0700 "$ROOT/start.sh"
echo "RC2 configured and healthy. Backups: $BACKUP. Restart: $ROOT/start.sh"
echo 'Optional Horizon is disabled; no checkpoint installed or overwritten.'