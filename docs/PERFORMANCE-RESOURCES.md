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

## Apply in two steps

1. Save the settings in the Web performance page.
2. On the host, in the installation directory, run `./apply-performance.sh`.

Web saves a private `performance.json` atomically in the existing disk-backed
web-only temporary volume (`/tmp/mice-performance` in the container). The
host explicitly reads it through Docker Compose exec; there is no new bind
mount, Docker socket in Web, host .env access from Web, timer, direct host
database connection, or application queue. The previous database values are
used only to prefill the form on upgrade (save again before first apply).
The old direct Python invocation without --apply is inert.

The host validates the eight allowlisted values and Docker resources, checks
for active jobs using the existing application, creates private backups,
updates .env, and recreates only affected running services with local images
and pull_policy: never. On old resolved Compose JSON exports, only the
allowlisted environment and memory/CPU fields are synchronized as literals
to avoid old Compose interpolation bugs. Source YAML is not rewritten.
Custom override conflicts are rejected; an explicitly marked override
created by the temporary Astra v2 workaround is updated only if it contains
exclusively known performance fields. No new override is created.
Failures before restart do not modify the working configuration; health
or runtime verification failures attempt rollback. Stop intake or use a
maintenance window to avoid new jobs during application. No volumes are deleted.

Status/actual resource snapshots are written back to the same web volume.
No automatic apply on upgrade; save and execute the host command explicitly.
The file is not a secret store and never contains passwords. The web
application retains its normal database audit of the save operation.
The existing web-tmp volume must be writable and retained across recreation.

For the host-side command, update both apply-performance.sh and
scripts/apply_performance.py through the normal offline update package.
Older packages remain readable. Only runtime image needs rebuilding for this
change; parser already supports the resource limits introduced in PR 120.

## Targeted recreation

For numeric tuning, the actual consumers are web (configuration display),
parser (sandbox concurrency/address-space and resource limits), and analysis
(worker concurrency and resource limits). The source Compose no longer
passes unused numerical variables to other services. Older resolved
portable JSON may retain duplicated variables; the host synchronizes them
but ignores their runtime differences in known non-consumers. Custom
unknown services are treated conservatively. Changing the unified-analysis
routing switch is different and can require a wider set of services.

The script prints the exact restart list before stopping anything. Publisher
and beat use 30-second stop timeouts, web/intake use 120 seconds, and actual
workers retain their longer graceful shutdown timeouts. SIGINT/SIGTERM
requests cancellation at a safe command boundary and attempts rollback of
the files and touched services. Do not send SIGKILL: an interrupted operation
that cannot roll back retains its marker and private backup for inspection.
Publisher finishes its current publish on SIGTERM and exits before claiming
another intent. No change to work-item durability or sandbox limits.
Disabling unified analysis is refused while pending `analysis.analyze` jobs
remain: drain them before switching, so the parser does not reject old work.


## Extended compute resource limits

The performance page also supports neural (shared with neural-training),
ocr-parser, ocr-surya, semantic and ml memory/CPU pairs. On older offline
installations these values may not be present in the web environment. Leave
both fields empty to preserve the installed limits; specify both to change
them. The host command synchronizes literal JSON/YAML and source interpolation
using the existing safety checks. It does not activate inactive profiles.
Actual limits appear after the next explicit host apply. The parser/analysis
reserve check remains mandatory; additional limits are individual ceilings,
not reserved allocations. Watch simultaneous peak RSS and host CPU load.

Existing offline updates retain Compose and .env; no automatic resource
change, new dependency, Docker socket or model conversion is introduced.
Neural-training uses the same quota keys as neural by design; applying a
new neural pair changes both declarations and recreates only running affected
services. Wait for active jobs to finish before applying.


## Bounded OCR and neural parallelism

Optional settings (omitting a value preserves the existing configuration):

| Key | Default | Allowed |
| --- | ---: | --- |
| MICE_NEURAL_CONCURRENCY | 1 | 1–4 |
| MICE_NEURAL_THREADS | 0 | 0–32 (0 = native defaults) |
| MICE_OCR_PARSER_CONCURRENCY | 1 | 1–32 |
| MICE_SURYA_CONCURRENCY | 1 | 1–4 |
| MICE_SURYA_GATEWAY_CONCURRENCY | 2 | 1–3 |
| MICE_OCR_QUEUE_SIZE | 3 | 0–16 |
| MICE_OCR_SLOT_WAIT_SECONDS | 5 | 0–30 |

OCR slots are independent of the unified parser switch. Surya gateway
uses a separate bounded health/resource pool, and forwards only known
diagnostic reason headers. Its request bodies are buffered; its cap
remains conservative to avoid memory exhaustion. Increasing backend slots
does not bypass sandbox, request size, PID, memory or wall-clock limits.
Transient OCR errors retain the existing durable retry/deferral path,
but distinguish busy, queue full, timeout, transport and execution errors.
No OCR failure is treated as a successful analysis.

Neural concurrency is a Celery prefork process count, not a thread count.
Each process may load its own model cache. The explicit native thread
budget is applied before Celery imports (OMP/MKL/OpenBLAS); verify actual
Torch intra/inter-op behavior in the worker and avoid oversubscription.
Start by measuring 1 process x 4 threads versus 2 processes x 2 threads,
with 4 CPU and adequate RAM. Do not assume both configurations fit 5 GiB
without measuring real model peaks. Keep Surya at one slot until measured.
Test queue pressure, real OCR output, repeated deferrals, and unchanged
detection quality before deployment.

No inference engine changes here. This change requires rebuilding the
affected runtime, parser, OCR, Surya and neural images according to the
repository dependency graph; validate the offline package and existing
portable configuration before applying. No GitHub Actions.
