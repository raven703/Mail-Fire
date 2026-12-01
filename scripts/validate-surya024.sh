#!/bin/sh
# Candidate-only validation. Does not start or alter the deployed stack.
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
out=${RESULTS_DIR:-/home/user/mice-pr50-results}
image=${SURYA_IMAGE:-mice-security-pr50-surya:0.24.0-ubuntu26.04}
mkdir -p "$out"
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/surya024-db-before.txt"
docker image inspect "$image" > "$out/surya024-image.json"
docker run --rm --pull=never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --pids-limit 256 --memory 6g --cpus 2 \
    --tmpfs /tmp:rw,noexec,nosuid,size=1g -e HOME=/tmp -e PYTHONPATH=/app \
    -v "$root:/source:ro" --entrypoint /app/.venv/bin/python "$image" \
    /source/surya/test_adapter.py > "$out/surya024-adapter-tests.log" 2>&1
docker run --rm --pull=never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --pids-limit 256 --memory 6g --cpus 2 \
    --tmpfs /tmp:rw,noexec,nosuid,size=1g -e HOME=/tmp -e PYTHONPATH=/app \
    -v "$root:/source:ro" \
    -v /usr/share/fonts/truetype/dejavu:/usr/share/fonts/truetype/dejavu:ro \
    --entrypoint /app/.venv/bin/python "$image" /source/surya/test_smoke.py \
    > "$out/surya024-smoke.json" 2> "$out/surya024-smoke.log"
docker run --rm --network none --read-only --tmpfs /tmp:rw,size=32m \
    -e UV_CACHE_DIR=/tmp/uv --entrypoint uv "$image" \
    pip check --python /app/.venv/bin/python > "$out/surya024-dependencies.log" 2>&1
for variant in candidate baseline; do
    target=$image
    if [ "$variant" = baseline ]; then target=mice-security-pr50-surya:ubuntu26.04; fi
    trivy image --scanners vuln --timeout 20m --parallel 2 --skip-db-update \
        --skip-java-db-update --format json --output "$out/surya024-$variant-trivy.json" "$target" \
        > "$out/surya024-$variant-trivy.log" 2>&1
done
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/surya024-db-after.txt"
cmp "$out/surya024-db-before.txt" "$out/surya024-db-after.txt"