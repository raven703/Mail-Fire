# Analysis and parser resource settings

The existing administrator performance page now accepts memory (MiB) and
CPU quotas for parser/analysis, alongside concurrency and sandbox virtual
address space (512–8192 MiB). The defaults remain unchanged: parser 3 GiB /
2 CPU; analysis 1 GiB / 1 CPU, unless already configured. Existing values
such as MICE_ANALYSIS_MEMORY=4g retain their meaning.

Unified mode requires analysis concurrency <= parser concurrency and a
conservative parser budget of concurrency * per-process address-space limit
+ 1024 MiB for broker/helpers. RLIMIT_AS is not RSS and helper processes have
separate limits; this calculation is not an OOM guarantee. Host validation
reserves at least 2048 MiB beyond the two container budgets and checks each
CPU quota against Docker host CPU count. Other containers can require much
more; the UI warns at 70% of Docker host memory. No change to network,
Landlock, seccomp, process lifetime or isolation.

Example for a Docker host with 30 GiB and at least 5 CPUs: start with 5/5,
2048 MiB sandbox AS, parser 12288 MiB / 5 CPU, analysis 4096 MiB / 3 CPU.
4096 MiB AS at 5 slots requires at least 21504 MiB parser budget. Measure
RSS, OOM, CPU and throughput on representative files; do not treat these
as proven capacity recommendations.

## Save without container restart

1. Set values in the web performance page and choose «Записать в .env без
   перезапуска». The web process stores a validated request in PostgreSQL.
2. On the host run `python3 scripts/apply_performance.py`. If the existing
   optional host timer is active, it will process the request automatically.
3. The host checks real Docker host limits, validates the effective Compose
   candidate, creates a private backup and writes only the allowlisted
   variables. It does not restart containers. A portable JSON installation
   is parameterized only for the allowlisted fields; source YAML is not rewritten.
4. After active jobs finish, run the exact targeted `docker compose up -d
   --no-deps --no-build --force-recreate ...` command shown by the script/UI.
   A simple restart cannot change container environment/cgroup settings.
5. Refresh the host snapshot by running the script again if no timer is active.
   Check actual container limits and pipeline health.

The existing automatic apply action remains optional and waits for active jobs.
No Docker socket or host .env mount in the web container. No new service,
dependency, migration, or forced application of values on upgrade.

Deploy runtime/parser together and update Compose/host script. On older
offline JSON exports the script handles the literal fields. Older YAML
deployments must receive the updated source Compose before applying;
the host rejects effective resource mismatches instead of rewriting YAML.
An old queued four-key performance request must be saved again after upgrade.
