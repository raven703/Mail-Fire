# RC2 development-PC validation — 2026-11-29

Scope: existing PR #29, `feature/mice-trainer`, requirements initially fetched
at `bd0c7b7`. No retraining, threshold fitting, new corpus experiments, or Horizon
publication. This is a configured release candidate, not production acceptance.

## Passing checks

* 132 targeted pytest tests: `tests/test_native_detection.py`,
  `tests/test_trainer_import.py`, `tests/test_trainer_infrastructure.py`,
  `tests/test_multiscale_context.py`, `tests/test_priority_detection.py`.
* 21 Django tests: `policy_engine.test_ru4`, `records.test_detection_settings`,
  `pipeline.test_inference`. A temporary rootless PostgreSQL 18.6 + pgvector
  0.8.1 was extracted under `/tmp/mice-rc2-pg`, listening only on loopback
  port 15439. UTF8 test DB created from template0. System PostgreSQL/Docker,
  unrelated worktree `/home/user/Mice`, and live databases were not changed.
* Real native five-model CPU import into temporary PostgreSQL: five eligible
  inactive models; second import with `--idempotent`: zero new models.
* Full generated package staged inactive, then applied and verified: twelve
  active canonical categories, 155 rules/alternatives, eight active policies,
  five exact compatible artifact bindings; no global publication.
* Two synthetic functional texts (the installer smoke fixtures) used real
  frozen artifacts and exact selected contexts, then native category evaluator
  and real PostgreSQL policy worker/incident persistence:
  * Financial: score `0.9946909546852112` >= `0.9941135048866272`, one selected
    ML finding, Commercial secrecy incident created.
  * Pricing: score `0.9992308616638184` >= `0.002263581147417426`, one selected
    ML finding, Commercial secrecy incident created.
  This was an in-process model→rule→policy→incident functional check, not a
  Docker/parser/broker E2E claim. The automated assembly command performs
  actual EML queue-to-incident smokes on the target installation.
* Exact input-token and character-offset comparison with frozen B1000
  `segments.py` on eight stored examples: PASS (8 fragments). No scores or
  quality metrics recalculated. Unit tests also exercise multiwindow stride64
  and oversized-subject bounded subdivision.
* Django `check`, changed-file Ruff, `git diff --check`, Bash `-n`, native
  `docker compose --profile neural-inference config --quiet`: PASS.
* `models.zip`: 436520339 bytes,
  `56e1722b3f9f70e16c7d2e9fab10f5896904aa75e3c761038cd5c4bba25a95e7`,
  byte-identical RC1 container and five original trained artifacts.

## Frozen configuration provenance

Financial v3 detection-config SHA256:
`6e86ab5a15cbd1a09fed3564e03cbf46c7666c1d630ec65f6d114291143a4ec9`.
`models.model-2.selected.single`: `paragraph.body.windows.max`, threshold
`0.9941135048866272`, artifact
`58bc941463ee873713016e0366a724aa36d6cc4ce90af19a69584ced6ea95f76`.

Pricing B1000 locked-configurations SHA256:
`1a5a92bbad161d03aa54afd9e6daa38bd7a927c41f3a6963ad8f06b6e75b6901`.
`standalone_pricing.RuBERT.tokens128.subject+fragment.top2_mean@f1`:
threshold `0.002263581147417426`. Saved ALL-CONFIGURATIONS row 480 associates
this exact objective with P 90.91%, R 100%, F1 95.24% on partial-100.
The alternative `@recall_p95=0.1518002152442932` and
`@recall=0.000694279617164284` are NOT selected. These are diagnostic results,
not independent quality guarantees. Frozen window semantics implemented
explicitly as `body-windows-b1000-v1`, distinct from v3 total context budget.

## Limits and broader regression results

Docker API socket denied this user; passwordless sudo unavailable. Therefore
full image build, service startup/health and parser/broker EML E2E were NOT
executed on this PC. The install script fails rather than claiming success
if its target health checks or either real EML smoke fails.

An attempted broad `pytest tests` collection hit preexisting
`tests/test_integrations.py` importing absent `app.integrations`. A subsequent
run excluding that test produced 280 passed, 17 failed, 2 skipped (before
fixing backward-compatible default argument handling in the changed importer).
Failures included missing YARA/OCR dependencies, sandbox/parser tests,
legacy/runtime environment expectations and importer command doubles. The
changed importer doubles and relevant infrastructure tests were corrected
and all 132 targeted tests then passed. The full broad suite was not
certified green; unrelated failures were not hidden or patched to weaken tests.

No downloaded checksum claim is made for a full public reverse download of
the large RC1 model archive. RC2 publication separately verifies uploaded
GitHub asset sizes and server-reported SHA256 digests against local assets.