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

# Completion plan — completed packaging, 2026-11-29

The user's latest instructions supersede the earlier functional-test plan.
Do not run application tests, trial containers, inference or offline deployment.

Completed:
1. Automatic working Compose/source discovery and separate release image creation.
2. Clean runtime/neural final lineage using local base and installed venv donors.
3. Explicit local release tagging and full immutable ID recording for all services.
4. READ ONLY configuration and bounded binary model export; no base64 duplication.
5. Required deployed model/embedded OCR weight presence and image-layer audit.
6. Installer scripts, portable Compose, per-file checksums and full archive readback.
7. Archive publication under exact requested name; previous successful output retained.

See VALIDATION.md for actual archive path, size, SHA-256, image/model inventory and
limitations. No working deployment tags, containers, volumes, settings or DB were
changed. Builds create temporary Docker build containers only, never application
validation containers. No pull/down/prune, working Compose build or migrations.

Remaining manual recipient task: install and accept on a separate offline host.
Keep the PR draft until recipient acceptance. No production alignment is needed.
