#!/bin/sh
# Technical package verification only; never starts or queries the application.
set -eu
cd "$(dirname "$0")"
for file in install.sh start.sh stop.sh compose.offline.json images.tar config.json manifest.json; do
    test -f "$file" || { echo "Missing package file: $file" >&2; exit 1; }
done
sha256sum -c SHA256SUMS
echo 'Package checksums verified. Application functionality was not tested.'