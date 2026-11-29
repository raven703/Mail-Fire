#!/usr/bin/env bash
# Package an explicitly prepared research staging directory. Never read live MICE.
set -euo pipefail
umask 077
usage() {
  echo "Usage: $0 pack STAGING EMPTY_OUTPUT | unpack DOWNLOADED_ASSETS NEW_DESTINATION" >&2
  exit 2
}
[[ $# == 3 ]] || usage
action=$1
src=$(realpath "$2")
dst=$(realpath -m "$3")
[[ -d "$src" && ! -e "$dst" ]] || { echo "Source must exist and destination must not exist" >&2; exit 1; }
case "$dst/" in "$src/"*) echo "Destination inside source" >&2; exit 1;; esac
for cmd in tar gpg sha256sum split python3; do command -v "$cmd" >/dev/null; done
case "$action" in
  pack)
    # Require the agent's reviewed inventory, including exact source provenance.
    [[ -s "$src/TRANSFER-MANIFEST.json" && -s "$src/ENVIRONMENT.txt" ]] || {
      echo "Missing reviewed manifest or environment report" >&2; exit 1;
    }
    # All links must already be materialized as ordinary files, including HF snapshots.
    if [[ -n $(find "$src" ! -type d ! -type f -print -quit) ]]; then
      echo "Staging contains non-regular entries; materialize symlinks first" >&2; exit 1
    fi
    mkdir -p "$dst"
    (
      cd "$src"
      find . -type f ! -path './FILES.sha256' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > FILES.sha256
      sha256sum --strict -c FILES.sha256 >/dev/null
      tar --format=posix -cf - .
    ) | gpg --symmetric --cipher-algo AES256 --compress-algo none --output - \
      | split -b 1500m -d -a 4 - "$dst/mice-trainer-transfer.tar.gpg.part-"
    (
      cd "$dst"
      sha256sum mice-trainer-transfer.tar.gpg.part-* > SHA256SUMS
      sha256sum --strict -c SHA256SUMS
    )
    echo "Encrypted parts created. Verify by unpacking into a separate directory before publication."
    ;;
  unpack)
    (
      cd "$src"
      sha256sum --strict -c SHA256SUMS
    )
    # Match exactly the listed parts; reject extra, missing or unordered names.
    python3 - "$src" <<'PY'
import pathlib, re, sys
p = pathlib.Path(sys.argv[1])
lines = (p / "SHA256SUMS").read_text().splitlines()
names = []
for line in lines:
    m = re.fullmatch(r"[0-9a-f]{64}  (mice-trainer-transfer\.tar\.gpg\.part-\d{4})", line)
    if not m:
        raise SystemExit("Unexpected checksum manifest entry")
    names.append(m[1])
expected = [f"mice-trainer-transfer.tar.gpg.part-{i:04d}" for i in range(len(names))]
if not names or names != expected or sorted(x.name for x in p.glob("mice-trainer-transfer.tar.gpg.part-*")) != expected:
    raise SystemExit("Unexpected part sequence")
PY
    # Decrypt to a temporary file; do not extract unauthenticated partial data.
    mkdir -p "$(dirname "$dst")"
    temp=$(mktemp -d "$(dirname "$dst")/.mice-transfer.XXXXXX")
    trap 'rm -rf -- "$temp"' EXIT
    cat "$src"/mice-trainer-transfer.tar.gpg.part-* | gpg --decrypt --output "$temp/archive.tar"
    mkdir "$temp/content"
    # Check every archive member; no links, special files, traversal or duplicate paths.
    python3 - "$temp/archive.tar" "$temp/content" <<'PY'
import pathlib, sys, tarfile
with tarfile.open(sys.argv[1], "r:") as archive:
    seen = set()
    for member in archive:
        path = pathlib.PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts or not (member.isdir() or member.isfile()):
            raise SystemExit(f"Unsafe archive member: {member.name}")
        if path in seen:
            raise SystemExit(f"Duplicate archive member: {member.name}")
        seen.add(path)
    archive.extractall(sys.argv[2], filter="data")
PY
    (
      cd "$temp/content"
      sha256sum --strict -c FILES.sha256 >/dev/null
      [[ -s TRANSFER-MANIFEST.json && -s ENVIRONMENT.txt ]]
    )
    [[ ! -e "$dst" ]]
    mv -T "$temp/content" "$dst"
    echo "Verified research bundle restored to $dst"
    ;;
  *) usage;;
esac
