#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/scripts/deployment_bundle.py" export --with-images --offer-image-update --output MICE-production.tar.gz "$@"
