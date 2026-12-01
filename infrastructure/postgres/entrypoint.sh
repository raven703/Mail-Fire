#!/bin/sh
set -eu
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    : "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD required for initialization}"
    user=${POSTGRES_USER:-postgres}
    database=${POSTGRES_DB:-$user}
    umask 077
    password=$(mktemp)
    trap 'rm -f "$password"' EXIT
    printf '%s\n' "$POSTGRES_PASSWORD" > "$password"
    initdb -D "$PGDATA" --encoding=UTF8 --username="$user" --pwfile="$password" --auth-host=scram-sha-256 --auth-local=trust
    rm -f "$password"
    trap - EXIT
    pg_ctl -D "$PGDATA" -o '-c listen_addresses= -k /var/run/postgresql' -w start
    psql -v ON_ERROR_STOP=1 -U "$user" -d postgres --set=db="$database" <<'SQL'
SELECT format('CREATE DATABASE %I', :'db') WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SQL
    pg_ctl -D "$PGDATA" -m fast -w stop
    printf '\nhost all all all scram-sha-256\n' >> "$PGDATA/pg_hba.conf"
fi
test "$(cat "$PGDATA/PG_VERSION")" = 17
exec postgres -D "$PGDATA" -c listen_addresses='*' "$@"