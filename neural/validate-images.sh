#!/bin/sh
# Sequential validation/scans of both images; no production Compose or mounts.
set -eu
root=$(pwd)
sha256sum "$HOME/.cache/trivy/db/trivy.db" > neural/ubuntu-results/db-before.txt
trivy --version > neural/ubuntu-results/trivy-version.txt
for component in neural semantic; do
    out="$root/$component/ubuntu-results"
    for variant in original ubuntu; do
        if [ "$variant" = ubuntu ]; then tag=ubuntu26.04; else tag=original; fi
        image="mice-security-pr50-$component:$tag"
        docker image inspect "$image" > "$out/image-$variant.json"
        docker run --rm --network none --entrypoint dpkg-query "$image" \
            -W '-f=${binary:Package}\t${Version}\t${db:Status-Status}\n' > "$out/packages-$variant.tsv"
        docker run --rm --network none --entrypoint python "$image" -c \
            'import importlib.metadata as m,json,sys; print(json.dumps({"python":sys.version,"packages":{d.metadata["Name"].lower().replace("_","-"):d.version for d in m.distributions()}},indent=2))' \
            > "$out/python-$variant.json"
        docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
            --pids-limit 128 --memory 3g --cpus 2 --tmpfs /tmp:rw,noexec,nosuid,size=768m \
            -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_DATASETS_OFFLINE=1 \
            -e WANDB_DISABLED=true -e DJANGO_SECRET_KEY=isolated-pr50-only \
            -e EMBEDDING_CACHE_DIR=/opt/embedding-models -e PYTHONPATH=/app \
            -v "$root/app:/app/app:ro" -v "$root/records:/app/records:ro" \
            -v "${NEURAL_MODELS:-/home/user/Mice/data/models}:/models:ro" \
            -v "$root/$component/test_inference.py:/test.py:ro" \
            --entrypoint python "$image" /test.py > "$out/inference-$variant.log" 2>&1
        docker run --rm --network none --read-only --tmpfs /tmp:rw,size=32m \
            -e UV_CACHE_DIR=/tmp/uv --entrypoint uv "$image" \
            pip check --python /app/.venv/bin/python > "$out/dependencies-$variant.log" 2>&1
        docker run --rm --network none --read-only --tmpfs /tmp:rw,size=32m \
            -e DJANGO_SECRET_KEY=isolated-pr50-only --entrypoint python "$image" \
            manage.py check > "$out/django-$variant.log" 2>&1
        trivy image --scanners vuln --timeout 20m --parallel 2 --skip-db-update --skip-java-db-update --format json \
            --output "$out/trivy-$variant.json" "$image" > "$out/trivy-$variant.log" 2>&1
    done
    docker image ls "mice-security-pr50-$component" --format '{{.Tag}} {{.Size}}' > "$out/image-sizes.txt"
done
sha256sum "$HOME/.cache/trivy/db/trivy.db" > neural/ubuntu-results/db-after.txt
cmp neural/ubuntu-results/db-before.txt neural/ubuntu-results/db-after.txt