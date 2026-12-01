# PR 50 accepted Ubuntu 26.04 cutover — 2026-12-01

All eleven audited local images are now selected by standard Compose and offline
export. Standard application Dockerfiles reuse accepted images, without package
or model installation. Component build recipes remain available for maintenance.
No image build, pull, model download, regression suite, benchmark or training run
was performed for this cutover. Optional training workers are not started.

The existing PostgreSQL volume is retained: PostgreSQL 17.12/vector 0.8.7 unchanged.
Ownership changed from 999 to 997 for the Ubuntu postgres account. Its existing
en_US.utf8 locale was generated using the already installed localedef into the
mice_postgres-locales volume mounted at /usr/lib/locale. Existing databases were
reindexed and collation versions refreshed after glibc 2.36 -> 2.43 migration.
This locale volume is required for this migrated deployment; no packages fetched.

RabbitMQ retained its volume, Erlang cookie and original node hostname, supplied
through MICE_RABBIT_HOSTNAME in the deployment .env. All old 4.2 feature flags were
enabled before starting 4.4.1. Existing queues, including the dead-letter queue,
were retained. No user-data volume was deleted.

Nginx serves the repository static directory read-only; its healthcheck checks
both configuration and HTTP 200 on the stylesheet. Converter and maintenance
now have healthchecks. Surya uses network none and private Unix socket gateway.

Running profiles: neural-inference, semantic, ml-inference, ocr-surya. All 23
running services reached healthy; migrate exited 0. SMTP and directory import
remain opt-in; model-training workers remain stopped. No browser/UI test run.

Deployment command (existing secrets remain outside Git):

    docker compose --env-file /home/user/Mail-Fire/.env -f /home/user/mice-pr50-ubuntu/compose.yaml up -d --no-build --pull never

Residual Medium/Low findings remain as recorded in SECURITY-UBUNTU26-PR50.md.
This user-authorized cutover does not claim full regression/security-zero status.
