# ML artifact memory optimization

## Scope and rollout

Base: main `d4dcbda49de6a44d94d57408ab4e623d0b7a7c41`.
No detector, threshold, model publication or context-setting changes.
The earlier local threshold/UI patches are preserved separately in Git stash;
they are not part of this PR. Local compose/.env are not published.

Apply migration `records.0011_model_artifact_identity` before updating application
workers. It hashes legacy bytea in 1 MiB chunks and copies artifacts inside
PostgreSQL, one model/transaction at a time. It checks preexisting checksum
metadata, is restartable, and leaves historical inference artifacts intact.
The migration needs additional disk space for previously unregistered artifacts.
Creating/saving model bytes registers their immutable copy atomically; bulk
inserts or QuerySet updates of artifact bytes bypass this contract and must not
be used by model writers. Existing training/import paths use Model.save().

Analysis selects active models plus eligible explicitly selected SHA-256 values
using an indexed field. The query defers artifact; no model bytes enter the
coordinator. Historical jobs without artifact_size use SQL length(data), not
data retrieval. Model deletion does not delete snapshot artifacts.

## Decoded-model cache

One process-local cache shared by neural and TF-IDF inference. Keys are engine
family/SHA-256; no source archive is retained in keys or decoded values.
Cache lookup happens before fetching the artifact from PostgreSQL. On a miss,
bytes are length/checksum verified and neural ZIP members are copied in 1 MiB
chunks with existing path/member/unpacked-size guards retained.

`MICE_MODEL_CACHE_MB` defaults to 1024 per worker process.
`MICE_MODEL_CACHE_RESERVE_FACTOR` defaults to 4 (compressed artifact bytes).
Reservations are conservative admission estimates, **not an RSS hard limit**:
library imports, allocators, model architecture and inference tensors also use
memory. Size these settings alongside worker concurrency/container memory.
LRU entries are evicted and garbage-collected before loading the next model;
glibc malloc_trim is best effort. Models larger than the residency budget run
uncached after eviction, rather than silently disabling detection.
Prediction and eviction are serialized inside a worker process. Prefork workers
have independent caches. Native workers already serialize individual tasks.

The existing per-call prediction cache is unchanged: context, subject and text
remain in its key; decision thresholds remain outside it.

## Diagnostics

`ml_snapshot` logs selected count, zero artifact bytes, elapsed time and process
peak RSS. `ml_model_cache` logs hits/misses/loads/evictions, cache reservations,
actual artifact SELECT count/bytes/read duration, load time and process peak RSS.
These are application artifact-transfer counters, not total PostgreSQL wire
traffic. RSS is a process-lifetime high-water mark, not a per-stage delta.
No email text is logged.

## Reproducible checks

Targeted Django tests: records.test_model_artifacts, pipeline.test_model_cache,
pipeline.test_inference, records.test_model_finetuning.ModelFinetuningTests,
policy_engine.test_ml_selection, policy_engine.test_rule_forms.
Use a disposable PostgreSQL test DB, never a production migration for testing.

`python -m pipeline.test_ml_cache_benchmark --mode candidate --letters 20
--models MODEL_ID MODEL_ID` is an explicit, read-only real-artifact benchmark.
Run the same script with `--mode baseline` against main's ml_engines/ml_context
in an otherwise identical image. It compares raw scores and cold/warm timing
for identical inputs and selected models. Baseline traffic counts only worker
reads (coordinator overhead is intentionally excluded). It does not represent
independent model-quality validation or a full message/policy end-to-end test.

Acceptance is not established by unit tests alone. Real 20-letter comparison,
memory limits/OOM, inactive-model scaling, and full regression results must be
reported explicitly before marking the PR ready.

## Measured December 5, 2026

Read-only comparison using installed RuBERT models
`1671d23e-2062-435a-b93a-46e3c65b955e` and
`78335fbf-e8b8-4665-a4e8-b75158949f50`, twenty synthetic letters, alternating
models, one CPU thread, test container 2 GiB RAM/no swap, identical dependencies:

| Metric | Baseline main ML engine | Candidate |
|---|---:|---:|
| Total seconds | 116.270 | 12.650 |
| Cold first letter seconds | 16.625 | 12.487 |
| Warm mean letter seconds | 5.2445 | 0.00858 |
| Artifact SELECTs | 40 | 2 |
| Artifact bytes read | 4,338,766,540 | 216,938,327 |
| Process peak RSS MiB | 1652.02 | 1327.23 |
| Candidate cache hits/misses | — | 38 / 2 |

Maximum absolute difference across all 40 scores: **0.0**. Both completed under
the same 2 GiB test limit. Host was under memory pressure (7.5 GiB, full swap),
so these timings are illustrative rather than a controlled hardware benchmark.
The reference image overlays main's ML engine/context onto the same installed
neural dependencies; it is not a full main production deployment.

36 targeted tests pass, including PostgreSQL registration/backfill, rollback,
snapshot SQL excluding artifact fields with forty unused models, zero SQL on
warm cache, twenty letters/three cache keys, TF-IDF decoding, context/threshold
isolation and finetuning. makemigrations --check reports no changes.

An expanded 41-test run had one UI assertion failure:
`records.test_detection_settings.DetectionSettingsTests.test_evidence_shows_scores_reason_fragments_and_escapes_text`.
The assertion expects an old heading that is absent from main's current evidence
template. The test passes on the older deployed template/reference image, so it
cannot be claimed to pass on current main. No unrelated UI fix is included.
Full suite, actual full-message pipeline replay, real SetFit/TF-IDF numerical
comparison, and large real-artifact inactive-model scaling remain open. No
production services or database migrations were changed by this PR's tests.