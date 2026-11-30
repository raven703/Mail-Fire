#!/bin/sh
# Reuses built candidate images and local OCR models; no production resources.
set -eu
root=$(pwd)
sha256sum "$HOME/.cache/trivy/db/trivy.db" > parser/detect-secrets-results/db-before.txt
for component in parser ocr; do
    if [ "$component" = ocr ]; then directory=ocr-parser; backend=rapidocr;
    else directory=parser; backend=disabled; fi
    out="$root/$directory/detect-secrets-results"
    image="mice-security-pr50-$component:ubuntu26.04"
    name="pr50-detect-secrets-$component"
    docker run -d --name "$name" --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 96 --init --memory 3g --cpus 2 \
        --tmpfs /tmp:rw,noexec,nosuid,size=256m -e OCR_BACKEND="$backend" \
        -e DATABASE_URL=synthetic-must-not-escape \
        -v "$root/parser/test_functional.py:/parser_test.py:ro" \
        -v "$root/ocr-parser/test_functional.py:/ocr_test.py:ro" "$image" >/dev/null
    trap 'docker logs "$name" > "$out/service.log" 2>&1; docker rm -f "$name" >/dev/null 2>&1 || true' EXIT HUP INT TERM
    sleep 3
    docker exec "$name" python /parser_test.py > "$out/functional.log" 2>&1
    if [ "$component" = ocr ]; then
        docker exec "$name" python /ocr_test.py > "$out/ocr-functional.log" 2>&1
    fi
    docker exec "$name" python -c \
        'import shutil,importlib.metadata as m; assert shutil.which("gitleaks") is None; assert m.version("detect-secrets")=="1.5.0"; print("Only detect-secrets 1.5.0; obsolete executable absent")' \
        > "$out/scanner-inventory.txt"
    docker exec "$name" python -c \
        'import hashlib,json; from pathlib import Path; print(json.dumps({str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in Path("/opt/ocr-models").rglob("*") if p.is_file()},sort_keys=True,indent=2))' \
        > "$out/models.json"
    docker logs "$name" > "$out/service.log" 2>&1
    docker rm -f "$name" >/dev/null
    trap - EXIT HUP INT TERM
    docker image inspect "$image" > "$out/image.json"
    docker run --rm --network none --entrypoint dpkg-query "$image" \
        -W '-f=${binary:Package}\t${Version}\n' > "$out/packages.tsv"
    trivy image --skip-db-update --skip-java-db-update --format json \
        --output "$out/trivy.json" "$image" > "$out/trivy.log" 2>&1
done
sha256sum "$HOME/.cache/trivy/db/trivy.db" > parser/detect-secrets-results/db-after.txt
cmp parser/detect-secrets-results/db-before.txt parser/detect-secrets-results/db-after.txt