# MICE full offline Linux amd64

## Build

Run `./offline/build.sh` from the builder checkout. Python 3 standard library and
local Docker Engine/Compose are required on the build host. Compose/source paths
are discovered from the working deployment labels; use --project if ambiguous.
The builder NEVER downloads. Horizon and Semantic are mandatory regardless of
production flags. Missing/corrupt assets fail before image creation/DB export.

One-time Semantic network preparation (explicit authorization only):

```sh
python3 offline/prepare_semantic.py --allow-download \
  --source /absolute/working/source --pip /absolute/existing/pip
```

This downloads Linux amd64 Python 3.12 wheels for requirements.semantic.lock and
the exact ONNX repository selected by FastEmbed 0.9.1, verifies upstream file
identities and saves dist/semantic-preparation/SEMANTIC.json plus wheelhouse and
model cache. It never imports models or executes inference. Preserve this local
cache for future network-free builds, including after application updates.
Horizon uses existing deployment mounts/model repositories or the explicit
MICE_OFFLINE_HORIZON_DIR override; its revision must match app/horizon.py.
Only the five verified upstream Horizon runtime files are selected, not the
containing benchmark directory, eval, training or download metadata.

Runtime/neural reuse keys include filtered working-source files, Docker recipe,
base ID and dependency donor ID. Unchanged existing release images are reused.
Semantic keys include runtime ID, recipe and checksums of lock/wheels/model files.
Its native worker uses the existing MICE FastEmbed/pgvector architecture. A new
Semantic image is built without network from local wheels only when necessary.
No PyTorch/CUDA/OCR reinstall or unrelated image rebuild occurs. Horizon is cached
by content, packaged once as a read-only bind mount at /opt/horizon; Semantic's
fastembed HF cache is embedded once under /opt/embedding-models. RuBERT and
SetFit base checkpoints are mandatory for a complete deployment, including
when inference artifacts contain their own weights. The builder checks real
mounts and local data/models, offline-models, models and optional-models
directories, even when the working mount is empty. Explicit local overrides:
MICE_OFFLINE_RUBERT_DIR, MICE_OFFLINE_SETFIT_DIR, MICE_OFFLINE_HORIZON_DIR.
A complete shared RuBERT/SentenceTransformer checkpoint is packaged once and
mounted read-only at both /opt/neural-models/rubert and /opt/neural-models/setfit.
The manifest records checksums and portable directories. No download is performed;
missing weights/tokenizer/pooling metadata fail the build. Only allowlisted model
files are copied, not training datasets or cache contents.
The historical horizon-pr39-assets/checkpoint location is also discovered;
existing Horizon revision/hash checks still apply.

Every image has a separate release tag and full ID in manifest.json. Configuration
export uses PostgreSQL REPEATABLE READ READ ONLY. Only categories/rules/policies,
approved settings and eligible inference models are exported. Source users,
passwords, mail, attachments, incidents, audits, datasets and reference documents
are not copied. ML binary artifacts are stored once, not base64 duplicated in JSON.
External LLM is not bundled; its deployment gate remains false.

## Activation versus availability

Horizon and Semantic weights, dependencies and workers are present even when
production detectors are disabled. Their deployment gates are permitted in the
portable Compose, but the imported database detector flags are forcibly FALSE.
After installation enable either through the existing detector UI. This does not
require downloads, dependency installation or container rebuilds. The Semantic
worker starts with the stack; detection stays disabled until the UI flag changes.
Supply your own reference documents and index them using the native UI. No source
reference documents/indexes are transferred. Horizon additionally requires native
hypothesis rules and CPU/GPU choice; availability does not certify inference.

## Install on the separate offline server

Prerequisites: Linux x86_64, compatible Docker Engine/Compose plugin, POSIX shell,
coreutils and tar already installed. Source packaging uses Engine 29.1.3 and
Compose 2.40.3. Reserve at least 35 GB for archive, extraction and loaded images,
plus runtime memory (neural defaults 8 GB, semantic 2 GB). No Git, pip or host
Python is required for installation.

```sh
sha256sum -c MICE-offline-linux-amd64.tar.gz.sha256
tar -xzf MICE-offline-linux-amd64.tar.gz
cd MICE-offline-linux-amd64
./verify.sh
./install.sh
```

Installation loads local release images, creates a randomly named isolated
mice-offline-* project, generates private fresh credentials, creates empty DB/
broker volumes, migrates ONLY that destination DB, imports approved configuration
and weights, creates admin and starts services. No test suite is run. An existing
.env blocks reinitialization; diagnose interrupted installs without deleting
credentials for already-created volumes. Secrets/admin password are in .env.
Open http://127.0.0.1:18080; use a separately configured secure tunnel/TLS for
remote access. start.sh starts the isolated stack; stop.sh preserves its data.
Pull policy is never and application networks are internal except nginx edge.

## Technical validation only

Checks: file/model presence and metadata, local artifact checksums, image export,
all layer digests/prohibited paths (including lower layers), Compose structure,
archive readback and SHA-256. No pytest/unittest, Django checks, model startup,
inference, trial deployment or performance tests. Native dependency operation and
actual offline installation are accepted manually by the recipient.

Successful output: dist/MICE-offline-linux-amd64.tar.gz and its .sha256 file.
Previous successful archive is retained with a timestamp. Failures never replace
it. Builder locks/marked temporary cleanup do not affect unrelated artifacts.
No production restarts, migrations, writes, volume copies, latest retags, pull,
down or prune are performed. Only separate image build steps create containers.
