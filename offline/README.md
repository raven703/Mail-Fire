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