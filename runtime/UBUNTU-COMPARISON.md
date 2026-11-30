# Runtime Ubuntu 26.04 alternative — PR #50

Validated 2026-11-30, linux/amd64, starting at 9fa648d. Only `runtime/` files
are added. No default Dockerfile, business logic, Compose or system settings are
changed. Accepted converter/parser/OCR images and production MICE are untouched.

## Build and compatibility

`Dockerfile.ubuntu` uses official Ubuntu release/updates/security main/universe
repositories, dist-upgrade and no recommended packages. No backports, PPA,
private patches or system package compilation. CPython 3.12.16 is copied from
the official Python slim image, preserving the existing 3.12 ABI and cached wheels.
The original is the existing local Bookworm `mice-runtime:latest`, preserved as
`mice-security-pr50-runtime:original`, not a rebuilt PR Trixie image.

Existing Python dependencies are reused from the local seed. Compatible updates:
HTTPX 0.28.1 -> 0.29.0, pgvector 0.4.2 -> 0.5.1, Uvicorn 0.54.0 -> 0.55.0.
Django 5.2.19 LTS and python-dateutil 2.9 remain: major upgrades are outside this
compatibility-focused migration. Exact Runtime-only closure is pinned in
`requirements.ubuntu.lock`; uv pip check passes for 43 distributions. No model or
heavy ML dependency is downloaded.

The image preserves `/app/.venv`, CPython 3.12, `uv`, UV_LINK_MODE, mice UID 10001,
`/state`, PATH and worker command. These are used by Training/Neural/Semantic
Dockerfiles. uv is deliberately retained for derived builds (not removed merely
to reduce scan counts). Source-layout and inherited app contracts are unchanged.
Derived images were neither rebuilt nor retagged; their complete ML inference
compatibility remains to be validated in their own stages. Optional Tcl/Tk GUI
libraries from the slim Python donor are not installed; Runtime is headless.

tzdata is explicitly installed: an initial regression run identified missing
timezone data; installing the official package eliminated all three new errors.
The unused, unowned Ubuntu base-image pebble service manager is removed.

Build from the repository root with the local seed present:

```sh
docker tag mice-runtime:latest mice-security-pr50-runtime:original
docker build -f runtime/Dockerfile.ubuntu -t mice-security-pr50-runtime:ubuntu26.04 .
sh runtime/test-isolated.sh
```

## Results

| Metric | Original Runtime | Ubuntu candidate |
| --- | ---: | ---: |
| Docker displayed size | 477 MB | 518 MB |
| image inspect Size bytes | 109394845 | 125201381 |
| Installed dpkg packages | 105 | 97 |
| Python distributions | 43 | 43 |
| CRITICAL | 9 | 0 |
| HIGH | 134 | 0 |
| MEDIUM | 208 | 49 |
| LOW | 150 | 5 |
| UNKNOWN | 22 | 0 |
| Total package/version/CVE findings | 523 | 54 |
| Secret findings | 0 | 0 |

Findings decreased 89.7%; system packages decreased 7.6%. Size did **not** improve:
Docker's displayed aggregate increased about 8.6%, and its distinct inspect metric
increased 14.4%. Neither metric is rootfs du or guaranteed registry transfer size.
Full metadata and inventories are included. Advisory coverage differs across OSes;
counts are not proof that all vulnerabilities are absent.

Trivy 0.76.2 default vulnerability + secret scanning, unfiltered, with
`--skip-db-update --skip-java-db-update` on both images. DB SHA256 before/after
matches. Full reports and version/DB timestamps are in `ubuntu-results/`.
All 54 remaining findings have no FixedVersion in the frozen official advisory
database (status affected), and are documented in `remaining-findings.json`; no custom
fixes or vulnerability suppressions are applied. AppScreener was not run.

## Functional validation

Both images pass Django system check and migrations on an ephemeral PostgreSQL
17.12/pgvector database. Both execute the same 261 Django tests: **247 passed,
13 skipped, 1 failed**, with no new candidate errors. The shared pre-existing
failure is
`records.test_performance_settings.PerformancePageTests.test_save_and_export_are_not_hot_application`.
The complete logs are retained; this report does not claim a green full suite.

Both images pass real ASGI/Uvicorn HTTP `/api/health`, PostgreSQL SELECT/pgvector,
RabbitMQ JSON publish/consume/ack, and real prefork Celery maintenance worker
startup/control ping. This tests live broker communication, not eager-mode Celery.
No arbitrary business task was submitted to production or to the test workers.

The test script creates its own internal Docker network, separate PostgreSQL and
RabbitMQ containers using local images, tmpfs data, and no host ports or production
volumes. Application containers use nonroot, read-only root, no capabilities,
no-new-privileges and noexec/nosuid tmpfs; assertions verify these properties.
All test services/network are removed at completion. Shared test credentials are
synthetic and are never used by working MICE.