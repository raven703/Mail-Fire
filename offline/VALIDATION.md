# Full offline detector packaging status

## Full-detector follow-up — blocked on local Semantic assets

The new requirement supersedes the reduced-package policy below: Horizon and
Semantic must be present regardless of activation. `build.sh` now performs an
unconditional local preflight **before** release-image creation, DB export or
Docker save; absent/unconfirmed assets fail closed and preserve the old archive.
`required_models()` no longer treats disabled Horizon/Semantic as optional.

Confirmed Horizon candidate: `Horizon-Labs/multilingual-zeroshot-base`, revision
`a9a5a24e58c794a0f7532d3de842236435a9ae22`, locally under
`/home/user/hf-model-benchmark-data/models/horizon`. The five upstream runtime
files match local Hugging Face revision/ETag metadata; safetensors bounds,
ModernBERT classification architecture and binary entailment labels pass static
inspection. Weight SHA-256:
`9c3f0e6138983c703a30a95e006b881225af39463b9f8cd5532e71999b1a1e73`.
The containing benchmark directory is NOT approved for recursive copying. Only
config.json, model.safetensors, tokenizer.json, tokenizer_config.json and
special_tokens_map.json may be selected. No model load/inference was performed.
The existing neural donor metadata contains torch 2.15.0, transformers 5.23.0,
tokenizers 0.23.3; runtime compatibility was not functionally certified.

BLOCKER: no local mice-semantic image, fastembed installation/wheel, or ONNX
cache for sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 was found.
MICE uses FastEmbed 0.9.1 through its existing semantic worker and pgvector, not
PyTorch SentenceTransformer inference. Neural does not contain fastembed; parser
has onnxruntime but that alone is insufficient. Host Python 3.14 environments
cannot substitute a Python 3.12 image dependency environment.

No new archive/images were created, no dependencies installed or downloaded.
The preflight command exited 1 before any image build/export or DB query. Previous
archive remains the reduced package described below, NOT the requested full one.

Remaining implementation after suitable LOCAL Semantic assets are supplied:
- Verify resolver-selected cache layout/revision against fastembed metadata and
  inspect local semantic image dependencies without starting application code.
- Include native semantic Compose service even if absent from production.
- Mount only validated Horizon files and semantic cache, content-addressed once.
- Allow deployment gates in offline Compose, set database detector flags false:
  UI toggles cannot override a false environment gate (pipeline/inference.py).
- Exclude external LLM service/settings and keep its deployment gate false.
- Extend content-addressed reuse to model copies and Docker export/audit caches.
  Existing runtime/neural source+base+donor keyed image reuse remains unchanged.
- Finish preflight success path: currently generic Semantic ONNX presence is
  intentionally refused, even when an override directory is supplied. Supplying
  a directory alone does not complete this implementation or prove compatibility.
- Build, checksum and publish the new archive only when all requirements pass.

No assertion that UI-only offline activation is ready is made in this blocked
revision. No functional tests or application containers were launched.

---

## Previous packaging record (superseded where conflicting)

# Packaging result — 2026-11-29

Status: **archive created and technically verified**. No offline installation or
application functional certification was performed, as requested by the user.

- Archive: `/home/user/Mice-offline-auto/dist/MICE-offline-linux-amd64.tar.gz`
- Size: 5,357,664,297 bytes (4.99 GiB).
- SHA-256: `a415faf0d87dc7ce34a161eda64143a0101522953982581e5ed88a34ce1deded`
- 8 release images, 97 distinct layers: digest and prohibited-path audits passed.
- 202 allowlisted fixture objects, exported READ ONLY.
- Five selected inference artifacts: 2 RuBERT, 2 SetFit, 1 TF-IDF, binary files
  stored once with per-file SHA-256. Neural artifact ZIP integrity/weights checked.
- RapidOCR detector, Cyrillic recognizer and classifier weights present in OCR image.
- Horizon, Semantic and LLM are disabled in deployed flags; weights absent and
  explicitly not included. Enabling these requires separately supplied local models.
- Final archive read back completely; all packaged file SHA-256 values matched.
- No pytest/unittest, application/library/model startup, inference, test containers,
  trial deployment, production migrations or DB writes performed.
- Working container IDs/images/start times unchanged against prior inventory.

## Release images (full local immutable IDs)

- `mice-offline-release/runtime:3461fe6012b4afaf6bc7`
  `sha256:382dcc7634364be8422155f60df5d93a8bdfbae78802f16f5013777c40c9ee52`
- `mice-offline-release/converter:11cf44d3c60b50f0909c`
  `sha256:11cf44d3c60b50f0909c458b4203f535814918b8da61fd6a4daa5206b4564972`
- `mice-offline-release/db:b513c48566e4777cd337`
  `sha256:b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd`
- `mice-offline-release/frontend:72d64b71097ca5b6837d`
  `sha256:72d64b71097ca5b6837d893cf78fd82d0c42163fc10929b7759c08e34c047bd3`
- `mice-offline-release/neural:60c0ea14c2e902edc5c7`
  `sha256:3b513ae1e894ef095da23bb02e800791a1e88ff59d79aeb03757b0fcb5e4e9b8`
- `mice-offline-release/ocr-parser:38b2a6f411a2599c7cdd`
  `sha256:38b2a6f411a2599c7cdda4f52d2ea24e148de419ce01e8a0cc5dbd23df73bcfa`
- `mice-offline-release/parser:40506a95f2cfb0bd93c5`
  `sha256:40506a95f2cfb0bd93c5240eaaabc53a78118514ccf2788b6a1e6925015a7ece`
- `mice-offline-release/rabbitmq:a3afd4d8dcae7d2baccc`
  `sha256:a3afd4d8dcae7d2baccc92500da74516057ed3babb7d37cf405715bb7c798660`

## Model artifact checksums

- rubert: `66d3a4369dea7962944c6b0452749c6eccb429bd6214aeea2daa24c38ce37123` (108745353 bytes)
- setfit: `58bc941463ee873713016e0366a724aa36d6cc4ce90af19a69584ced6ea95f76` (108754730 bytes)
- tfidf: `63da6192db76315996800c19ced1f4b6d602cf20b4dc277d0624fc1118e69cfb` (3545012 bytes)
- rubert: `8617ba0545f07ebb0bcddff32e03c72632314f150fb9889ce9907f639eaa0dbf` (108744654 bytes)
- setfit: `442e46eec0bb9ddf4590e24103404e084dba1f0e3a1ad1070deb60c900cbf196` (108755992 bytes)

## Limitations

No claim of successful installation/inference is made. Acceptance on a separate
Linux amd64 offline host is delegated to the recipient. Python/base layer lineage
matches the installed dependency donors, but native import/runtime compatibility
was not functionally tested. No production reference documents are exported.
Training workers/services are not included. Packaging is offline and uses existing
local base/donor/service images; it cannot bootstrap missing dependencies from
nothing. Reproducibility means pinned recorded content/selection, not byte-identical
timestamps across configuration snapshots.

The first attempt used an older already-loaded audit implementation and correctly
refused publication for OCI index/config identity mismatch. The next attempt
refused publication because unordered Docker mount lists compared unequal. The
current implementation resolves OCI index identities and sorts mounts by target;
neither fix bypasses digest/privacy checks. Final build completed successfully.
