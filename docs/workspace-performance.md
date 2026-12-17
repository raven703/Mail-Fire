# Workspace performance — PR 139
Django, HTMX and PostgreSQL remain authoritative. No originals, attachment bodies, sessions, or evidence are cached. Browser fragments live only in bounded volatile memory (2 MiB, seven entries, 15 seconds). A current server-side authorization and exact PostgreSQL snapshot validator is required before reuse. Unrelated writes conservatively invalidate cache entries; measure hit rate under ingestion. Rolling ranges are anchored to five seconds. Speculative requests are serial, stop on a slow reply or hidden tab, and have a database statement timeout.

Date pagination uses signed, snapshot-bound keyset cursors for next/previous navigation, with exact OFFSET fallback when cursors expire, the snapshot changes, or a different sort is selected. Exact count cache uses opaque keys and signed integer values; other sorts and arbitrary jumps retain current behavior.

## Optional Redis
No new runtime dependency or mandatory service. The standalone compose.workspace-cache.yaml overlay must be explicitly selected with compose.yaml. Set MICE_WORKSPACE_REDIS_IMAGE to an already verified local image (do not pull in CI). Only web and Redis share the dedicated internal network; no published port, disk persistence or application data. Redis has a 256 MiB data cap and 384 MiB container limit. Do not connect additional containers or expose this network. The narrow scalar adapter accepts only this private service endpoint; it falls back to local memory/SQL if unavailable. The admin database tab reports memory and server keyspace counters. Validate the overlay with the target Docker version and test installation/export/update separately before enabling it in production.

## Summary and hot data
Migrations 0021 and 0022 add functional GIN/trigram, full-text and composite indexes and a rebuildable message_summary projection. Transactional triggers invalidate source changes; a unique sequence revision prevents concurrent refresh from marking changed data valid. Dirty rows use exact classification. Incident assessment is shared by message; no duplicated incident table. Background maintenance refreshes bounded hot/cold batches, prioritizing the last 48 hours. It does not preload originals or all messages into RAM. Administrative options control prefetch windows, projection, warm batch and SQL timing. CPU shares favor interactive web/database/frontend under contention; they are not reserved CPU quotas.

## Verification before merge
CI runs source syntax, isolated stdlib deployment tests and dependency-free JavaScript event tests; no Docker, image pulls, dependencies or model downloads. Visual acceptance and final load tests remain user-controlled.

## Follow-up verification (2026-12-17)

All database checks used disposable local PostgreSQL 17 / pgvector 0.8.7 with no network, published ports, working volumes or production settings. Clean migrations 0021/0022 succeeded; rollback to 0020 and upgrade with an existing message preserved the message and created a dirty summary. Migration 0023 repairs draft trigram indexes concurrently, skips already correct valid indexes, and retries invalid indexes. It is also needed by hosts that already installed the original PR migration.

Final targeted PostgreSQL suite: 9 tests passed, including a real cross-connection update during refresh, linked policy-job invalidation and draft-index repair. Migration consistency and both changed templates passed. The broader 14-test run had 13 passes and one environment error: the existing TF-IDF model-cache test requires sklearn, absent from the reused runtime image. No dependency was downloaded to conceal that limitation. Index repair reads source tables and needs temporary disk space for replacement GIN indexes; elapsed time, disk overhead and lock waits on production-sized data remain unmeasured. Initial migration 0021 still uses ordinary index creation, so a first installation on a populated database needs a maintenance window.

`LC_CTYPE=C` was a real defect: `pg_trgm` produced no Cyrillic trigrams and rechecked all 20,000 synthetic rows. Indexes and the Django lookup now share a necessary ASCII projection; the original Unicode predicate still rejects collisions and preserves escaping and search semantics. Search also includes extracted attachment text, not just filenames.

Representative `EXPLAIN (ANALYZE, BUFFERS)` on 20,000 synthetic messages, contents and attachments (warm local buffers; not a production benchmark):

| Query | Used index | Execution time |
| --- | --- | --- |
| Cyrillic subject | mice_msg_subject_trgm | 0.047 ms |
| Sender | mice_msg_sender_trgm | 0.035 ms |
| Recipients cast by Django | mice_msg_recip_trgm | 0.036 ms |
| Content substring | mice_content_text_trgm | 0.078 ms |
| Content full text | mice_content_fts_idx | 0.055 ms |
| Attachment name | mice_attachment_name_trgm | 0.039 ms |
| Attachment text | mice_attachment_text_trgm | 0.029 ms |
| OFFSET 19000 LIMIT 50 | mice_msg_date_id_idx | 3.348 ms / 4,128 buffer hits |
| Equal-date cursor seek, fixed | mice_msg_date_id_idx | 0.047 ms / 15 buffer hits |

The original OR-based keyset query scanned 19,000 preceding ties (8.235 ms). It now executes at most two bounded disjoint index ranges: remaining equal-date IDs, then dates beyond the boundary. Forward/backward traversal and invalid-cursor fallback are covered by PostgreSQL tests, including multiple dates and ties. This is not a measurement of the full list rendering or exact COUNT.

The temporary database had shared_buffers=128 MiB, work_mem=4 MiB, autovacuum/track_counts/track_activities enabled. pg_stat_statements and pg_prewarm are available but not installed/preloaded; no global tuning or working-server changes were made. Enabling statement statistics requires an explicitly planned restart/preload configuration; automatic prewarming is not enabled without workload evidence. No PgBouncer was introduced.

Browser event regressions cover stale-response suppression, visited search reuse, validated 204 responses and history invalidation. The server independently revalidates permissions, sessions and the PostgreSQL snapshot; deleting a message invalidates reuse. Volatile cache entries remain bounded and are never served without server validation. Redis stopped/OOM/restart error paths are tested with injected transport errors, not a real Redis process: this host has no verified Redis image.

## Optional Redis and offline tools

Set `MICE_WORKSPACE_REDIS_ENABLED=true` and `MICE_WORKSPACE_REDIS_IMAGE` to a verified local image to opt in on source installations. The shared Compose selector is used by deployment export, update/prepare-update and apply-performance; deploy.sh selects the same overlay. build.sh only checks availability of an enabled local cache image, never builds or pulls Redis. Existing exported bundles that already embed the Redis topology do not get a duplicate overlay. Disabled installations require no Redis image.

Redis is protected infrastructure during application deploy/update/performance apply: it is not stopped or recreated with application workers. Full offline export includes the enabled local Redis image in the existing image inventory and imports it through the existing checksum-verified bundle mechanism. Update preparation additionally carries `workspace-cache.tar`, image ID and SHA-256, and the overlay checksum when present. Update application validates that an enabled target already has the same image, refusing automatic infrastructure replacement; installing Redis for the first time requires a full offline deployment bundle or explicit administrator image import and overlay activation. No target-side pulls are allowed. Synthetic unit tests cover optional payload checksums and preservation of Redis topology; an actual Redis image round trip remains unverified.

The performance page controls permission to use an already installed Redis, scalar TTL (1–15 seconds), the Redis data budget (32–256 MiB), projection warm batch/window and clearing dedicated scalar caches. It does not launch containers. The adapter reapplies the bounded Redis budget at most every 30 seconds when writing, including after a restart. Container memory remains 384 MiB; no ports or persistent cache volume are added. Redis health is checked with redis-cli ping; the system database tab shows availability, memory, hits/misses/evictions. Warm cycles publish bounded timing/count metrics through existing Metric storage and technical retention.

## Existing model mechanisms and remaining acceptance work

RuBERT/SetFit and artifact ONNX sessions already use app/model_cache.py: process-local SHA/engine keys, an inference lock, byte-reservation admission, LRU eviction before loading and content-version identity. Oversized artifacts run uncached without changing detector eligibility. Horizon has single-entry PyTorch/ONNX caches and clears the alternate backend; its ONNX identity includes file identities and pinned checksums. DINOv2 and RapidOCR already have singleton loaders; semantic/Surya remain separate services. Existing regex caches are bounded in app/text_match.py and app/advanced_detectors.py. No second model cache or eager multi-model warmup was added. These mechanisms do not constitute a cross-service RSS/OOM guarantee, and the Web process cannot infer worker residency from its own cache.

Not yet demonstrated: real Redis exhaustion/restart and offline image transfer; complete process-residency telemetry for all model/LLM services; measured cache hit rates and warm-query plans during sustained ingestion; exhaustive concurrent transaction schedules and all settings/policy update paths; browser bulk selection across pages; representative incident risk/status EXPLAIN; final load/visual acceptance. Summary warming is bounded in result size, but release-version invalidation may still scan many rows: do not claim a proven absence of scans. These are merge-acceptance limitations, not successful checks.

For a future release rebuild runtime and nginx for Python/templates/JavaScript. Other images copying shared application code must follow the existing build dependency manifest; this work did not rebuild any image, change .env/compose.yaml, deploy or merge the PR. Include updated host tools and migration 0023 in the offline package; never export message_summary as authoritative configuration.
