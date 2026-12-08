#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v python3 >/dev/null 2>&1; then
    echo 'Ошибка экспорта [Python]: команда python3 недоступна. Установите Python 3.7+ или проверьте PATH.' >&2
    exit 1
fi
VERSION=$(git -c safe.directory="$HERE" -C "$HERE" show HEAD:VERSION)
    exec python3 "$HERE/scripts/deployment_bundle.py" export --with-images --offer-image-update --output "MICE-production-$VERSION.tar.gz" "$@"
