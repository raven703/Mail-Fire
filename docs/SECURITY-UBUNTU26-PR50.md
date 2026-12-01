# Ubuntu 26.04 standardization — PR 50

2026-12-01 continuation of cc8a582. Supersedes the Debian/Alpine candidate
selection in the earlier infrastructure evaluation; those reports remain history.
No production Compose invocation, live volumes, accepted-image rebuild or merge.

## One selected build per component

- PostgreSQL 17.12 / pgvector 0.8.7: pinned Ubuntu 26.04 base, signed official
  PGDG resolute-pgdg binary packages. No compilation. Nonroot UID/GID 997.
  The new entrypoint requires a password, initializes UTF8 with SCRAM host
  authentication, creates the requested database, and refuses non-17 PGDATA.
  It does not implement the upstream Docker init-script directory contract.
- RabbitMQ 4.4.1-management: existing pinned official candidate already reports
  Ubuntu 26.04. Reused unchanged, not rebuilt or downgraded to Ubuntu's 4.0 package.
- Nginx 1.30.8: pinned Ubuntu 26.04 base and signed nginx.org **stable** Ubuntu
  repository, exact binary package 1.30.8-1~resolute. UID/GID 101, /tmp writable.
- Surya 0.24.0: existing Dockerfile, cached wheels, verified local upstream
  llama.cpp release binaries and GGUF models. No model/dependency redownload.
  Selected tag is mice-security-pr50-surya:0.24.0-loopback; old image preserved
  only as evidence, not an alternative selected implementation.

Optional overrides: compose.infrastructure-pr50.yaml and compose.surya024-pr50.yaml.
Base deployment/offline-export defaults deliberately unchanged: these are
candidate delivery artifacts, NOT a declaration that the old defaults satisfy
the new OS policy. Do not deploy until restored-data migration and full MICE
regression are accepted. GPU override remains historical/unvalidated for 0.24.

## Surya isolation and integration

The OCR worker has Docker network_mode none, nonroot identity, cap_drop ALL,
no-new-privileges, read-only rootfs and bounded writable /tmp. Explicit
MICE_SURYA_LOOPBACK_ONLY=1 permits socket syscalls only after checking that lo
is the sole interface, effective capabilities are zero and UID is nonzero.
Default parser socket denial is unchanged. Bridge-network opt-in fails closed.
The check also fails closed under filesystem confinement that hides /sys/class/net;
no Landlock filesystem permissions were broadened to work around that.

The worker receives HTTP over a volume-backed Unix socket, not an external
network. A bounded gateway using the **same selected image** exposes only parse
and health endpoints on the existing internal OCR network, with alias ocr-surya.
The worker cannot access the gateway's network namespace. The Unix socket volume
must be private to these services. This is not a generic HTTP proxy.

## Validation and scans

External evidence root: /home/user/mice-pr50-results.

- ubuntu-postgres-functional.log: PostgreSQL 17.12, UTF8, vector 0.8.7,
  extension/table/insert/distance assertion passed in disposable tmpfs.
- ubuntu-nginx-functional.log and ubuntu-nginx-http.log: exact MICE config,
  nonroot/read-only startup and expected 502 without backend passed.
- surya-loopback-russian.log: real three-line Russian OCR passed offline.
- surya-loopback-gateway-ocr.log/.exit: HTTP gateway -> Unix broker -> restricted
  subprocess -> real OCR passed (exit 0, expected fixture identifier recognized).
- surya-loopback-network.log: loopback roundtrip passed, external connect returned
  ENETUNREACH. surya-loopback-failclosed.log: bridge-network opt-in rejected.
- ubuntu-default-denial.log: default socket creation remains EPERM.
- ubuntu-targeted-tests.log: six gateway/adapter evidence tests passed.
- ubuntu-compose-validation.exit: combined optional overrides validate, exit 0.
- An additional host-run HTTP analysis test could not run as written because it
  hardcodes /app/tests/test_unified_analysis.py; five adjacent tests passed.
  This is not a successful full regression claim.

Full-image Trivy, unchanged local DB, offline scan, no suppressions:

| Selected image | Critical | High | Medium | Low | Unknown |
|---|---:|---:|---:|---:|---:|
| PostgreSQL / pgvector | 0 | 0 | 53 | 7 | 0 |
| Nginx | 0 | 0 | 39 | 5 | 0 |
| Surya 0.24.0 loopback | 0 | 0 | 58 | 5 | 0 |
| RabbitMQ (unchanged prior scan) | 0 | 0 | 58 | 5 | 0 |

Exact residual records, installed/fixed versions and image IDs are committed in
security-ubuntu26-residuals.json. Raw final scans are ubuntu-postgres-final-trivy,
ubuntu-nginx-trivy and surya-loopback-final-trivy files. Medium/Low remain; no
unfixable/applicability exemption is asserted. Frozen DB results are comparable
evidence, not a claim about a refreshed database.

ubuntu-os-audit-final.json verifies ID=ubuntu, VERSION_ID=26.04 for all eleven
selected component images (seven accepted, three changed, RabbitMQ). The gateway
uses the same Surya image. Accepted-seven before/after inspect records are in
ubuntu-standard-protected-{before,after}.json; no accepted image rebuilt.

Rollout gates: backup/restore, PostgreSQL ownership and extension upgrade tests,
RabbitMQ vendor-supported 4.2 -> 4.4 upgrade/feature flags, full MICE regression,
explicit security/deployment acceptance, then coordinated defaults/export change.
Never test these candidates against live persistent volumes. PR must not merge.