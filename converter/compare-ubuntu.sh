#!/bin/sh
# Run from the repository root; reports remain beside this script.
set -eu
root=$(pwd)
out="$root/converter/ubuntu-results"
mkdir -p "$out"
for variant in ubuntu debian; do
    if [ "$variant" = ubuntu ]; then
        file=converter/Dockerfile.ubuntu
        image=mice-security-pr50-converter:ubuntu26.04
    else
        file=converter/Dockerfile
        image=mice-security-pr50-converter:debian13-comparison
    fi
    docker build --pull -f "$file" -t "$image" converter > "$out/build-$variant.log" 2>&1
    docker image inspect "$image" > "$out/image-$variant.json"
    docker run --rm --network none --entrypoint dpkg-query "$image" \
        -W '-f=${binary:Package}\t${Version}\t${db:Status-Status}\n' > "$out/packages-$variant.tsv"
    name="mice-pr50-test-$variant"
    docker run -d --name "$name" --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges:true --pids-limit 128 --memory 768m --cpus 1 \
        --tmpfs /tmp:rw,noexec,nosuid,size=256m \
        -v "$root/converter/test_functional.py:/test_functional.py:ro" "$image" > /dev/null
    trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT HUP INT TERM
    sleep 2
    if [ "$variant" = ubuntu ]; then python=python3; else python=python; fi
    docker exec "$name" "$python" /test_functional.py > "$out/functional-$variant.log" 2>&1
    docker rm -f "$name" > /dev/null
    trap - EXIT HUP INT TERM
    trivy image --format json --output "$out/trivy-$variant.json" "$image" \
        > "$out/trivy-$variant.log" 2>&1
done
python3 scripts/security_scan_summary.py "$out/trivy-ubuntu.json" "$out/trivy-debian.json" > "$out/trivy-summary.json"