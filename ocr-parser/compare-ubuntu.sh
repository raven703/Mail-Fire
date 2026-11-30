#!/bin/sh
# Run from repository root. Uses only disposable containers and local seed images.
set -eu
out="$(pwd)/ocr-parser/ubuntu-results"
mkdir -p "$out"
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/trivy-db-before.txt"
trivy --version > "$out/trivy-version.txt"
docker build -f ocr-parser/Dockerfile.ubuntu -t mice-security-pr50-ocr:ubuntu26.04 . > "$out/build.log" 2>&1
for variant in original ubuntu; do
    if [ "$variant" = ubuntu ]; then image=mice-security-pr50-ocr:ubuntu26.04;
    else image=mice-security-pr50-ocr:original; fi
    docker image inspect "$image" > "$out/image-$variant.json"
    docker run --rm --network none --entrypoint dpkg-query "$image" \
        -W '-f=${binary:Package}\t${Version}\t${db:Status-Status}\n' > "$out/packages-$variant.tsv"
    docker run --rm --network none --entrypoint python "$image" -c \
        'import importlib.metadata as m,json,sys; print(json.dumps({"python":sys.version,"packages":{d.metadata["Name"]:d.version for d in m.distributions()}},indent=2))' \
        > "$out/python-$variant.json"
    name="mice-pr50-ocr-$variant-test"
    docker run -d --name "$name" --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 96 --init --memory 3g --cpus 2 \
        --tmpfs /tmp:rw,noexec,nosuid,size=256m -e OCR_BACKEND=rapidocr \
        -e DATABASE_URL=synthetic-must-not-escape \
        -v "$(pwd)/ocr-parser/test_functional.py:/ocr_test.py:ro" \
        -v "$(pwd)/parser/test_functional.py:/parser_test.py:ro" "$image" > /dev/null
    trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT HUP INT TERM
    sleep 2
    docker exec "$name" python /ocr_test.py > "$out/functional-$variant.log" 2>&1
    docker exec "$name" python /parser_test.py > "$out/parser-regression-$variant.log" 2>&1
    docker rm -f "$name" > /dev/null
    trap - EXIT HUP INT TERM
    trivy image --skip-db-update --skip-java-db-update --format json \
        --output "$out/trivy-$variant.json" "$image" > "$out/trivy-$variant.log" 2>&1
done
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/trivy-db-after.txt"
cmp "$out/trivy-db-before.txt" "$out/trivy-db-after.txt"
docker image ls mice-security-pr50-ocr --format '{{.Tag}} {{.Size}}' > "$out/image-sizes.txt"
python3 scripts/security_scan_summary.py "$out/trivy-original.json" "$out/trivy-ubuntu.json" > "$out/trivy-summary.json"
python3 ocr-parser/summarize.py