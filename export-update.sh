#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [ "$#" -lt 1 ]; then echo "Использование: bash export-update.sh inventory.json --signing-key private.pem" >&2; exit 1; fi
BASELINE="$1"
shift
exec python3 "$HERE/scripts/deployment_update.py" --directory "$HERE" --export "$BASELINE" "$@"