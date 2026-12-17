# Workspace performance — draft implementation
This change preserves Django, HTMX and PostgreSQL. It does not cache originals or attachment bodies, and keeps authenticated responses no-store. The browser only retains bounded list fragments in volatile memory; a fragment is reused only after server-side permission and PostgreSQL snapshot validation. On write-heavy systems conservative snapshot invalidation will reduce hit rate. Prefetch is serial, bounded, and stops on a slow request or hidden tab. Exact counts can use a process-local or optional Redis cache; no result or permission depends on cache availability. Rolling periods are anchored to a five-second interval for fragment requests.

Environment:
- MICE_WORKSPACE_PREFETCH_ENABLED=true
- MICE_WORKSPACE_SQL_TIMING=false (Server-Timing and aggregate route logs, no query text or parameters)
- MICE_WORKSPACE_REDIS_URL= (optional; redis-py and an internal Redis instance must be provisioned offline before enabling)

Migration 0021 creates PostgreSQL indexes during the normal offline update barrier. Measure migration time and disk usage on representative data. Verify plans using EXPLAIN (ANALYZE, BUFFERS) for search by Russian substring, body text, recipients, risk/status, and deep pages. No release image build or deployment is part of this draft.

Additional code: transactional message_summary invalidation and bounded refresh with hot/cold fairness, exact dirty fallback, shared incident assessment projection, live administrative options, summary counts and CPU scheduling weights. The projection is presentation-only; the existing exact filter remains authoritative for bulk actions. No mail body or original is stored in the projection.

Still to complete before marking ready: verify migration and fragment behavior against local PostgreSQL, integrate optional Redis into offline image/update manifests and settings, add transactional projection/invalidations for expensive DLP status and incident list summaries, implement scalable pagination and hot-data warming, resource priorities and cache monitoring, model residency audit. Do not claim these features are implemented yet.
