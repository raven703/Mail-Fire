# ML artifact memory optimization

## Scope and rollout

Base: main `d4dcbda49de6a44d94d57408ab4e623d0b7a7c41`.
No detector, threshold, model publication or context-setting changes.
The earlier local threshold/UI patches are preserved separately in Git stash;
they are not part of this PR. Local compose/.env are not published.

Apply migrations through `records.0012_backfill_model_artifacts` before updating
application workers. `0011` commits the schema atomically; `0012` hashes legacy
bytea in 1 MiB chunks and copies artifacts inside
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

An initial expanded 41-test run had one UI assertion failure:
`records.test_detection_settings.DetectionSettingsTests.test_evidence_shows_scores_reason_fragments_and_escapes_text`.
The assertion expected an old heading absent from main's current evidence
template. The continuation below updates this assertion without changing UI.

## Minimal acceptance continuation, December 5, 2026

Previously successful tests and the twenty-letter benchmark were not repeated.
Production DB, services, detector settings, thresholds and container limits were
not changed. Earlier local fixes remain in stash. Sensitive message content and
the copied DB are not published in the PR.

### Existing-database migration and interruption

Created `mice_pr68_acceptance` using a consistent pg_dump/pg_restore of the
existing 1.5 GB database (61 messages, six real models). An actual process exit
73 was injected on the first bytea chunk of the second model. The first model
remained committed, five remained pending, schema migration 0011 was recorded,
and backfill 0012 was not recorded. A normal `migrate records 0012` then completed
without duplicate-column errors or fake migration state. All six registered
artifacts equal their source bytea in PostgreSQL, including sizes and unique
SHA-256 identities. Resume took 5.881 s; Python peak RSS 67.38 MiB.

This check found/fixed a real issue in the original draft: non-atomic schema and
backfill in one migration were not restartable after committed DDL. Schema and
data are now separate migrations. Registration/backfill algorithms are otherwise
unchanged. makemigrations --check still reports no changes.

### Five saved-message full reanalyses

Used the copied original message blobs, current copied rules/settings, real
isolated parser, and native `enqueue -> claim/execute -> analyze -> neural.infer
-> policy.evaluate` handlers with durable jobs/fencing, not mocked inference or
stored-finding reevaluation. Jobs were executed directly in isolated worker
processes without publishing the copy's outbox to the production broker.
Worker environments and RAM/swap limits were copied unchanged from analysis
(4/8 GiB) and neural (5/10 GiB). No live service was restarted or redeployed.

| Saved message ID | Analysis stage s | Full job span s |
|---|---:|---:|
| 3cec2dbe-bcd8-4e73-8139-41126e6298a6 (previous OOM) | 2.003 | 484.549* |
| 0b654321-42e8-43f6-8dd9-05738717da2c | 1.665 | 22.557 |
| 3583eb19-4810-451d-85fe-ce5c5d18a39e | 2.153 | 10.193 |
| 3f97868b-7cd9-4efd-8745-ba78c4f7de94 | 1.958 | 10.444 |
| 0ff0ff1e-bcb1-4cba-ac11-ac3f8cb9c8a9 | 1.655 | 10.325 |

*The first span includes operator troubleshooting of copy schema compatibility,
not 484 seconds of inference: analysis finished in 2.003 s, native neural task
in 21.614 s; final policy tasks ran after the copy-only compatibility adjustment.
Completed analysis/inference were not repeated. The copy has extra NOT NULL
`mice_policy_evaluations.decisions/risk_findings` columns from the unrelated
deployed category-risk branch, absent on main. Set SQL defaults `[]` for these
two extra columns **only in the copy** so main can INSERT policy results. No
data or columns were removed, no risk/threshold settings changed, and unrelated
category-risk code was not added to this PR. One policy retry was required;
all twenty resulting jobs finished DONE and all five messages ANALYZED, with
empty engine_errors. This is a main-code replay, not validation of the other
branch's category-risk diagnostics. A parser-network attachment was also needed
for the isolated analysis container before the first successful parse.

On the previous-OOM message, commercial confidence remains
0.02203270699828863, cutoff 0.7, matched false, no commercial finding.
Other messages retain their actual model outcomes; findings were not suppressed.
Rules/settings fingerprints are identical before/after the completed replay.
SQL tracing on the four uninterrupted analysis runs found zero model binary
SELECTs. The initial completed run was not repeated just to obtain a new trace.

Container cgroup peaks: analysis **80,846,848 bytes (77.10 MiB)**; neural
**1,761,398,784 bytes (1679.80 MiB)**. Both report `oom=0`, `oom_kill=0`,
`max=0`; no model-worker process died. Neural process peak RSS 1390.12 MiB.
The actual three selected models exceed cache residency reservation together:
the last four letters incurred 12 loads/10 evictions. This is expected bounded
LRU behavior, not a claim that three heavy models all fit the default cache.
No cache-budget sweep or limit changes were performed.

### Real SetFit / TF-IDF equivalence

Same installed model bytes and dependencies, three texts (routine, commercial,
threat), two separate baseline/candidate processes. SetFit model
`250750ef-f8f8-41dc-8674-9c5c6b036c3d` and TF-IDF model
`ef8f12a3-38b8-43a5-bc32-b0f3e7587083`: six model/text cases, nine individual
scores; maximum absolute score difference **0.0**. Labels, thresholds, matched
and uncertain flags identical. Candidate fetched/deserialized each model once:
two misses/loads, four hits, two artifact SELECTs (112,299,742 bytes).
Small-run total times baseline/candidate 11.936/12.293 s; no speedup is claimed
for this cold-load equivalence check. Peak RSS 1323.45/1270.71 MiB.

### UI assertion

Updated only the failing test to expect the current heading "Фрагменты,
оценённые моделью ML", plus actual fragment coordinates/token count, model SHA
and version section. Script escaping and decision-reason checks retained. That
single test passes; no template/style changes, no full suite rerun.

Minimum requested acceptance is complete. Full suite and large-real-artifact
inactive-model scaling are intentionally not rerun/performed in this continuation.
The earlier GitHub checks were red; independent CI status must still be reviewed
before merge. Ready-for-review does not authorize merging or production rollout.