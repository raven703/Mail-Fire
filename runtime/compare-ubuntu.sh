#!/bin/sh
# Scan preserved images using one already-downloaded DB; never rebuild here.
set -eu
out=runtime/ubuntu-results
db=${TRIVY_CACHE_DIR:-$HOME/.cache/trivy}/db/trivy.db
sha256sum "$db" > "$out/trivy-db-before.txt"
trivy --version > "$out/trivy-version.txt"
for variant in original ubuntu; do
    if [ "$variant" = ubuntu ]; then image=mice-security-pr50-runtime:ubuntu26.04;
    else image=mice-security-pr50-runtime:original; fi
    trivy image --skip-db-update --skip-java-db-update --format json \
        --output "$out/trivy-$variant.json" "$image" > "$out/trivy-$variant.log" 2>&1
    docker image inspect "$image" > "$out/image-$variant.json"
    docker run --rm --network none --entrypoint dpkg-query "$image" -W \
        '-f=${binary:Package}\t${Version}\t${db:Status-Status}\n' > "$out/packages-$variant.tsv"
    docker run --rm --network none --entrypoint python "$image" -c \
        'import importlib.metadata as m,json,sys; print(json.dumps({"python":sys.version,"packages":{d.metadata["Name"]:d.version for d in m.distributions()}},indent=2))' \
        > "$out/python-$variant.json"
done
sha256sum "$db" > "$out/trivy-db-after.txt"
cmp "$out/trivy-db-before.txt" "$out/trivy-db-after.txt"
docker image ls mice-security-pr50-runtime --format '{{.Tag}} {{.Size}}' > "$out/image-sizes.txt"
python3 runtime/summarize.py