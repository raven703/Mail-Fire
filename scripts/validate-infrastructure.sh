#!/bin/sh
# Disposable containers only: no production networks, ports or volumes.
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
out=${RESULTS_DIR:-/home/user/mice-pr50-results}
mkdir -p "$out"
pg=mice-pr50-infra-pg
rmq=mice-pr50-infra-rabbit
web=mice-pr50-infra-nginx
cleanup() { docker rm -fv "$pg" "$rmq" "$web" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
docker run -d --name "$pg" --network none --memory 1g --cpus 1 \
    --tmpfs /var/lib/postgresql/data:rw,size=512m \
    -e POSTGRES_PASSWORD=temporary-pr50-test-only -e POSTGRES_USER=mice -e POSTGRES_DB=mice \
    pgvector/pgvector:0.8.7-pg17-trixie > "$out/infra-pg-container.txt"
i=0
until docker exec "$pg" pg_isready -U mice -d mice >/dev/null 2>&1; do
    i=$((i+1)); test "$i" -lt 90; sleep 2
done
docker exec "$pg" psql -v ON_ERROR_STOP=1 -U mice -d mice -c \
    "CREATE EXTENSION vector; CREATE TABLE smoke (id integer PRIMARY KEY, embedding vector(3)); INSERT INTO smoke VALUES (1,'[1,2,3]'); SELECT extversion FROM pg_extension WHERE extname='vector'; SELECT 1 / CASE WHEN (SELECT embedding <-> '[1,2,3]'::vector FROM smoke WHERE id=1)=0 THEN 1 ELSE 0 END AS vector_ok;" \
    > "$out/infra-postgres-functional.log" 2>&1
docker run -d --name "$rmq" --network none --memory 1g --cpus 1 \
    --user 999:999 --entrypoint sh \
    -e RABBITMQ_DEFAULT_USER=mice -e RABBITMQ_DEFAULT_PASS=temporary-pr50-test-only \
    -e RABBITMQ_DEFAULT_VHOST=mice rabbitmq:4.4.1-management \
    -c 'umask 077; printf "%s" pr50disposablecookie > /var/lib/rabbitmq/.erlang.cookie; exec docker-entrypoint.sh rabbitmq-server' > "$out/infra-rabbit-container.txt"
i=0
until docker exec "$rmq" rabbitmq-diagnostics -q check_running >/dev/null 2>&1; do
    i=$((i+1)); test "$i" -lt 90; sleep 2
done
docker exec "$rmq" rabbitmq-diagnostics -q check_local_alarms > "$out/infra-rabbit-functional.log" 2>&1
docker exec "$rmq" rabbitmqctl authenticate_user mice temporary-pr50-test-only >> "$out/infra-rabbit-functional.log" 2>&1
docker exec "$rmq" rabbitmqctl list_permissions -p mice >> "$out/infra-rabbit-functional.log" 2>&1
docker exec "$rmq" rabbitmq-plugins list -e >> "$out/infra-rabbit-functional.log" 2>&1
# Validate the exact MICE proxy configuration; resolve upstream only locally.
docker run -d --name "$web" --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --tmpfs /tmp:rw,size=32m \
    --add-host web:127.0.0.1 \
    --user 101:101 --entrypoint nginx \
    -v "$root/config/nginx.official.conf:/etc/nginx/nginx.conf:ro" \
    -v "$root/config/nginx.django.conf:/etc/nginx/conf.d/default.conf:ro" \
    nginx:1.30.8-alpine -g 'daemon off;' > "$out/infra-nginx-container.txt"
docker exec "$web" nginx -t > "$out/infra-nginx-functional.log" 2>&1
docker exec "$web" sh -c 'id; test "$(id -u)" != 0; wget -S -O /dev/null http://127.0.0.1:8080/ 2>&1 || true' >> "$out/infra-nginx-functional.log" 2>&1
# 502 is expected: the disposable test deliberately has no application backend.
grep -q '502 Bad Gateway' "$out/infra-nginx-functional.log"
echo PASS > "$out/infra-functional.result"