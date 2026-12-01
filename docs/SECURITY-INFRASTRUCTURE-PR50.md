# Infrastructure official-image remediation — PR 50

Historical evaluation: selected candidates are superseded by
SECURITY-UBUNTU26-PR50.md and the Ubuntu-only optional override.

Completed candidate evaluation 2026-12-01 from 357d235. Surya and its image are
preserved unchanged. No production service/volume or accepted image was updated.

## Selected immutable official releases

See `compose.infrastructure-pr50.yaml` for pinned registry digests. This is an
**opt-in candidate override**, not a production rollout or security acceptance.
Base Compose and offline export defaults are intentionally unchanged.

| Service | Candidate | Compatibility |
|---|---|---|
| PostgreSQL / pgvector | pgvector/pgvector:0.8.7-pg17-trixie | PostgreSQL 17.12, same database major 17; pgvector 0.8.7 |
| RabbitMQ | rabbitmq:4.4.1-management | Same major 4; same AMQP port, credentials and vhost contract |
| Nginx | nginx:1.30.8-alpine | Stable Nginx major 1; same port 8080 and existing proxy config |

pgvector image is published by the pgvector project (not Docker Official Images).
RabbitMQ and Nginx are Docker Official Images. No package builds, apt/apk overlays
or third-party code patches. Nginx vendor-unprivileged stable image was also
evaluated: it still contained Nginx 1.30.6 and 5 Critical/21 High. Requested
vendor tag 1.30.8-alpine did not exist. Selected Docker Official Nginx instead,
running UID/GID 101 with read-only rootfs and the existing no-new-privileges /
capability restrictions. Only runtime config moves writable paths into /tmp.

## Functional validation

`scripts/validate-infrastructure.sh` completed exit 0. Disposable containers,
network none, no published ports, no production volumes:

- PostgreSQL initialized, readiness passed; CREATE EXTENSION vector, table,
  insert and vector distance assertion passed (extension 0.8.7).
- RabbitMQ booted, check_running and local alarms passed; authenticated MICE
  test user and verified configure/write/read permissions on vhost mice;
  management plugins enabled. A private disposable Erlang cookie is created by
  UID 999 for the test: automatic cookie creation failed with EACCES on this
  host. Existing production cookie was neither read nor changed.
- Nginx configuration check passed with actual MICE proxy config; nonroot HTTP
  listener replied 502 as expected with no application backend in the isolated
  test. This is a startup/routing smoke test, not full application regression.
- Combined Compose plus override validates with `docker compose config --quiet`.

RabbitMQ 4.2 -> 4.4 persistent-data migration was NOT tested. Same-major protocol
smoke is not evidence that an in-place persisted-state upgrade is safe. Before
rollout, back up data, review vendor upgrade path/feature flags and test restored
data. Likewise PostgreSQL/pgvector extension update on restored data and complete
MICE regression remain rollout gates. Never attach these test images to live
volumes merely to test them.

## Trivy and unresolved vulnerabilities

Full-image scans, same unchanged frozen DB (SHA256 in external infra-db-before /
after files), no suppressions. Comparison against actual deployed local baseline
images, including `mice-web:latest` for Nginx, is in SECURITY-ALL-IMAGES-PR50.md.
Raw JSON/logs/exit evidence: `/home/user/mice-pr50-results/infra-*` (outside Git).

- pgvector candidate: 2 Critical / 155 High. 382 records have no FixedVersion,
  including 1 Critical and 71 High. 196 records already name a package fix;
  they are NOT classified as unfixed. Official selected image has not included
  those fixes. High count is worse than baseline; **not security accepted**.
- RabbitMQ: 0 Critical / 0 High. 43 records have no FixedVersion; 20 name fixes.
  58 Medium / 5 Low remain. No vulnerability applicability exemptions claimed.
- Nginx: 0 Critical / 6 High. All 16 records name package fixes; six High are
  libxml2 CVEs (CVE-2026-11979, 86138, 86139, 86140, 86142, 86143), installed
  2.13.9-r3, fixes r4/r5. Await refreshed official image; **not zero-High accepted**.

Exact package/CVE/version/fix records, including findings without a reported
official fix, are retained in `security-infrastructure-residuals.json`. A blank
FixedVersion means the frozen scanner database has no fix, not proof no newer
vendor advisory exists. No scanner result was suppressed or downgraded based
only on passing smoke tests. No claim that official updates removed all CVEs.

Seven accepted images and paused Surya image are compared byte-for-byte via
before/after inspect records in external results. PR must not be merged yet.