#!/bin/sh
# No Compose, production network, host ports or production volumes.
set -eu
root=$(pwd)
out="$root/runtime/ubuntu-results"
network=mice-pr50-runtime-test
cleanup() {
    docker logs runtime-test-worker > "$out/worker-last.log" 2>&1 || true
    docker logs runtime-test-web > "$out/web-last.log" 2>&1 || true
    docker rm -f runtime-test-web runtime-test-worker runtime-test-db runtime-test-rabbit >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT HUP INT TERM
docker network create --internal "$network" >/dev/null
docker run -d --name runtime-test-db --network "$network" \
    -e POSTGRES_DB=runtime_test -e POSTGRES_USER=runtime_test -e POSTGRES_PASSWORD=isolated-test-only \
    --tmpfs /var/lib/postgresql/data:rw,size=512m pgvector/pgvector:pg17 >/dev/null
docker run -d --name runtime-test-rabbit --network "$network" \
    -e RABBITMQ_DEFAULT_USER=runtime_test -e RABBITMQ_DEFAULT_PASS=isolated-test-only \
    -e RABBITMQ_DEFAULT_VHOST=runtime_test --tmpfs /var/lib/rabbitmq:rw,size=256m \
    rabbitmq:4.2-management >/dev/null
for service in db rabbit; do
    count=0
    until { if [ "$service" = db ]; then docker exec runtime-test-db pg_isready -U runtime_test; else docker exec runtime-test-rabbit rabbitmq-diagnostics -q ping; fi; } >/dev/null 2>&1; do
        count=$((count + 1)); [ "$count" -lt 60 ]; sleep 2
    done
done
for variant in original ubuntu; do
    if [ "$variant" = ubuntu ]; then image=mice-security-pr50-runtime:ubuntu26.04;
    else image=mice-security-pr50-runtime:original; fi
    run() {
        docker run --rm --network "$network" --read-only --cap-drop ALL \
            --security-opt no-new-privileges:true --tmpfs /tmp:rw,noexec,nosuid,size=128m \
            -e DJANGO_SECRET_KEY=isolated-test-only-not-production \
            -e MICE_DB_HOST=runtime-test-db -e MICE_DB_PORT=5432 -e MICE_DB_NAME=runtime_test \
            -e MICE_DB_USER=runtime_test -e MICE_DB_PASSWORD=isolated-test-only \
            -e MICE_BROKER_URL=amqp://runtime_test:isolated-test-only@runtime-test-rabbit:5672/runtime_test \
            "$image" "$@"
    }
    run python manage.py check > "$out/check-$variant.log" 2>&1
    run python manage.py migrate --noinput > "$out/migrate-$variant.log" 2>&1
    run python manage.py test identity pipeline policy_engine records --noinput --verbosity 1 > "$out/regression-$variant.log" 2>&1 || echo 'FAILED: inspect regression log' > "$out/regression-$variant.failed"
    for role in web worker; do
        if [ "$role" = web ]; then set -- python -m uvicorn mice.asgi:application --host 0.0.0.0 --port 8000;
        else set -- python -m pipeline.worker; fi
        docker run -d --name "runtime-test-$role" --network "$network" --read-only --cap-drop ALL \
            --security-opt no-new-privileges:true --tmpfs /tmp:rw,noexec,nosuid,size=128m \
            -e DJANGO_SECRET_KEY=isolated-test-only-not-production \
            -e MICE_DB_HOST=runtime-test-db -e MICE_DB_PORT=5432 -e MICE_DB_NAME=runtime_test \
            -e MICE_DB_USER=runtime_test -e MICE_DB_PASSWORD=isolated-test-only \
            -e MICE_BROKER_URL=amqp://runtime_test:isolated-test-only@runtime-test-rabbit:5672/runtime_test \
            -e MICE_WORKER_GROUP=maintenance \
            -v "$root/runtime/test_integration.py:/app/runtime_test.py:ro" "$image" "$@" >/dev/null
    done
    sleep 5
    docker exec runtime-test-web python /app/runtime_test.py > "$out/integration-$variant.log" 2>&1
    docker logs runtime-test-worker > "$out/worker-$variant.log" 2>&1
    docker logs runtime-test-web > "$out/web-$variant.log" 2>&1
    docker rm -f runtime-test-web runtime-test-worker >/dev/null
done