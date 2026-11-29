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

# MICE offline Linux amd64

## Build on the working MICE host

```sh
./offline/build.sh
```

Requires Python 3 (standard library), local Docker Engine/Compose, running MICE
web for read-only configuration export, and local dependency/base images. It
discovers Compose labels and the actual working source directory. If several
MICE projects exist, use `--project NAME`. Default output is `dist/` next to the
builder repository; override using `--output /absolute/path`.

The builder creates separate `mice-offline-release/*` tags. Clean runtime/neural
images are assembled from the working source (including local fixes), the local
Python base, and existing installed dependency environments. Their base layer
prefix must match. No dependency installation, model download, CUDA compilation,
pull or external service is used. Existing parser/OCR/frontend/converter and DB/
broker images are selected explicitly by full ID and exported under release tags.
Historical unavailable running images are never restored or silently substituted.
The manifest records each deployed-to-release selection and source checksum.

No working container is restarted/recreated. No production migration, DB write,
volume copy, source edit, settings update, down or prune is performed. Application
configuration export uses PostgreSQL REPEATABLE READ READ ONLY transactions.
Only categories, live rules, policies, approved detector settings and selected
eligible inference models are included. No source users/passwords, mail,
attachments, incidents, audit, datasets, inference history or test results.

Self-contained RuBERT/SetFit and TF-IDF artifacts are stored once as binary files
under models/database, not base64 duplicates in fixtures. Model files have SHA-256
checksums. OCR weights are retained inside the OCR image, not copied a second
time. Horizon/Semantic/LLM follow deployed enable flags: disabled engines are
listed as not required; missing weights for an enabled engine fail the build.
Enabling an excluded optional engine later requires its local model/image.
Reference documents are not exported; reference-backed categories fail closed.

The existing architecture and deployment inference switches are retained. A clean
DB does not include production reference documents. Optional external integrations
are excluded and must be configured separately on the destination.

Only technical packaging validation is performed: mandatory files/weights,
successful Docker export, image/layer SHA-256 and prohibited-path audit, archive
readback, per-file checksums. Library modules named `datasets` are installed
dependencies, not MICE training datasets. No pytest/unittest, application/model
startup, inference, performance checks, test containers or trial deployment runs.
Compatibility of native dependencies is not functionally certified by packaging.

Successful output: `MICE-offline-linux-amd64.tar.gz` and `.tar.gz.sha256`.
Previous successful archives are preserved as timestamped files. A lock prevents
concurrent builds. Only marked builder-owned temporary work directories are
cleaned; unrelated files and completed archives are never removed.

## Install on the separate offline server

Prerequisites already installed: Linux amd64, compatible Docker Engine with
Compose plugin, POSIX shell, sha256sum, tar and coreutils. No Git, pip, Python
dependency build or internet is required. Use Docker/Compose versions compatible
with the exported OCI images and Compose features (source uses Docker 29.1.3,
Compose 2.40.3). Reserve at least 30 GB disk for archive, extraction and loaded
images, plus runtime RAM (neural service defaults to 8 GB).

```sh
sha256sum -c MICE-offline-linux-amd64.tar.gz.sha256
tar -xzf MICE-offline-linux-amd64.tar.gz
cd MICE-offline-linux-amd64
./verify.sh
./install.sh
```

`verify.sh` checks package file presence and SHA-256 only, never the application.
Installation loads release images, generates fresh private credentials and a
random isolated `mice-offline-*` Compose project, creates empty DB/broker volumes,
applies migrations **on the destination only**, imports configuration/model files,
creates a fresh admin and starts services. No automatic application test suite is
run. Existing `.env` prevents accidental reinitialization. Interrupted installs
need diagnosis; do not delete credentials for already-created volumes.

Open `http://127.0.0.1:18080`; admin password is in private `.env`. Remote access
requires a separately configured secure tunnel/TLS. `./start.sh` and `./stop.sh`
target only the isolated installation; stop preserves data. Application networks
are internal; only nginx joins the published edge network. Pull policy is never.

The recipient performs full installation/functionality acceptance manually. The
archive is technically verified, not certified by a trial offline deployment.