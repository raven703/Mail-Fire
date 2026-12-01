# Surya 0.24.0 candidate: built, security scanned, OCR BLOCKED

Historical no-sockets result. The subsequent explicitly authorized loopback-only
integration passed real OCR; see SECURITY-UBUNTU26-PR50.md for current evidence
and remaining rollout gates.

2026-12-01, PR 50. This is not a successful production replacement.

The Ubuntu 26.04 candidate `mice-security-pr50-surya:0.24.0-ubuntu26.04`
built successfully. Embedded full GGUF and projector match pinned upstream
SHA256 values. Official stable Surya 0.24.0 dependencies pass pip check and
three adapter contract tests. No third-party patches were created.

Full-image Trivy completed successfully against the existing frozen DB:

| Candidate | Critical | High | Medium | Low |
|---|---:|---:|---:|---:|
| Previous Ubuntu Surya 0.14.7 | 4 | 39 | 69 | 7 |
| Surya 0.24.0 full candidate | 0 | 0 | 58 | 5 |

Raw evidence outside Git: `/home/user/mice-pr50-results/surya024-full-trivy.json`,
`surya024-full-trivy.exit` (0), build log/exit, adapter tests, CLI debug logs.
No finding suppression. This vulnerability result is not functionality approval.

## Blocking functional result

Real offline smoke test FAILED: no recognized blocks. Investigation under the
unchanged MICE seccomp network-denial policy found the official llama.cpp
v1.1.0 CLI itself aborts with `failed to get a free port` (return code -6).
Surya's official stdio fallback therefore does not work with this backend and
the existing no-sockets policy, despite upstream fallback support in Python.
The adapter now rejects empty results instead of silently reporting success.
No sockets were allowed, no isolation relaxed, no custom backend patches added.

CPU/GPU production replacement and fully functional offline OCR are NOT claimed.
Old Compose/export references deliberately remain until a working replacement
passes the required smoke gate. No production service or accepted image changed.
No CER/WER or performance benchmark is required or run for this continuation.

## Infrastructure continuation

Official images selected without custom builds, keeping PostgreSQL major 17,
RabbitMQ major 4, Nginx major 1:

- `pgvector/pgvector:0.8.7-pg17-trixie`
- `rabbitmq:4.4.1-management`
- `nginx:1.30.8-alpine` (upstream stable branch)

Downloaded under new tags, not over deployed image tags. Trivy jobs write to
`/home/user/mice-pr50-results/infra-*-trivy.*`. These are investigation candidates,
not deployment-approved versions. No database volume attached or upgraded.
Startup/SQL-extension, RabbitMQ health and Nginx configuration smoke tests remain
to be completed before pinning Compose/export to their immutable digests.

Seven accepted image inspect records were saved before this continuation in
`accepted-seven-before-surya024.json`; compare with after record before acceptance.