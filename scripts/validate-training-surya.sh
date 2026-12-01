#!/bin/sh
# Run from repository root; all reports stay outside Git. No training is run.
set -eu
root=$(pwd)
out=${RESULTS_DIR:-/home/user/mice-pr50-results}
mkdir -p "$out"
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/db-before.txt"
for component in training surya; do
    for variant in original ubuntu; do
        if [ "$variant" = ubuntu ]; then
            image="mice-security-pr50-$component:ubuntu26.04"
        elif [ "$component" = training ]; then image=mice-training:latest
        else image=mice-ocr-surya:0.14.7; fi
        prefix="$out/$component-$variant"
        docker image inspect "$image" > "$prefix-image.json"
        docker run --rm --pull=never --network none --read-only --cap-drop ALL \
            --security-opt no-new-privileges:true --pids-limit 256 --memory 6g --cpus 2 \
            --tmpfs /tmp:rw,noexec,nosuid,size=1g \
            -e HOME=/tmp -e XDG_CACHE_HOME=/tmp/cache -e HF_HUB_OFFLINE=1 -e PYTHONPATH=/app \
            -e TRANSFORMERS_OFFLINE=1 -e OCR_BACKEND=surya -e TORCH_DEVICE=cpu \
            -e DETECTOR_MODEL_CHECKPOINT=/opt/surya-models/detector \
            -e RECOGNITION_MODEL_CHECKPOINT=/opt/surya-models/recognizer \
            -v /usr/share/fonts/truetype/dejavu:/usr/share/fonts/truetype/dejavu:ro \
            -v "$root/$component/test_functional.py:/test.py:ro" \
            --entrypoint /app/.venv/bin/python "$image" /test.py > "$prefix-functional.log" 2>&1
        docker run --rm --pull=never --network none --read-only --tmpfs /tmp:rw,size=32m \
            -e UV_CACHE_DIR=/tmp/uv --entrypoint uv "$image" \
            pip check --python /app/.venv/bin/python > "$prefix-dependencies.log" 2>&1
        docker run --rm --pull=never --network none --entrypoint /app/.venv/bin/python "$image" -c \
            'import importlib.metadata as m,json,sys; print(json.dumps({"python":sys.version,"packages":{d.metadata["Name"].lower().replace("_","-"):d.version for d in m.distributions()}},indent=2))' > "$prefix-python.json"
        docker run --rm --pull=never --network none --entrypoint dpkg-query "$image" \
            -W '-f=${binary:Package}\t${Version}\n' > "$prefix-packages.tsv"
        trivy image --scanners vuln --timeout 20m --parallel 2 --skip-db-update \
            --skip-java-db-update --format json --output "$prefix-trivy.json" "$image" \
            > "$prefix-trivy.log" 2>&1
    done
done
sha256sum "$HOME/.cache/trivy/db/trivy.db" > "$out/db-after.txt"
cmp "$out/db-before.txt" "$out/db-after.txt"