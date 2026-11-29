# MICE offline Linux amd64

## One-command build on the working installation

```sh
./offline/build.sh
# Only if several MICE installations exist:
./offline/build.sh --project mice --output /absolute/path/to/releases
```

For explicitly reviewed **offline-only** image replacements, use
`./offline/build.sh --project mice --image-plan /absolute/path/selection.json`.
The JSON maps service names to `{"from": "sha256:...", "to": "sha256:...", "reason": "..."}`.
Both IDs must be full and the source must match the inspected running deployment.
Mutable target tags and stale plans are rejected; substitutions are printed and
recorded in the distribution manifest. No production image/container is modified.
See `offline/COMPLETION_PLAN.md` for the current inventory, clean dependency-reuse
Dockerfile and minimal zero-production-restart completion steps. The context
preparer only creates local files and prints builds; it never executes them.

Prerequisites: Python 3 standard library, Docker daemon read access, Compose,
and a running MICE web container. Docker/Compose must already be installed on
the destination too; this bundle does not redistribute the host operating system
or Docker packages. No network is used by the builder. No pip installation needed.

The builder identifies MICE via Compose container labels; reads the actual
deployment Compose files; selects only deployed services and their immutable
image IDs, including stopped migration services. It exports existing images by ID
without tagging, building, pulling, loading or creating Docker objects. Mutable
tags may differ from the images actually running: this is intentional.

Configuration is read in PostgreSQL repeatable-read READ ONLY transactions.
Only categories, live rules, nonarchived policies, explicitly approved global
settings, and selected/active eligible inference models are exported. Dataset
foreign keys and evaluation metrics are removed. User preferences, accounts,
integration destinations, secrets, histories, reference documents, messages,
attachments and incidents are not exported. Reference-backed categories fail
closed instead of silently losing their reference material.

Model hashes come from live ML rules and publication records. Self-contained
RuBERT/SetFit ZIPs are transferred in bounded chunks and verified locally without
loading pickle weights or running inference in production. They are stored once
in the configuration fixture, not duplicated as inference-history artifacts.
Read-only declared model mounts are discovered from Docker, never by scanning
benchmark/trainer directories. Embedded image weights are not copied separately.
Unknown mount types/files, external endpoints and unsupported dependencies fail
closed. Training-only services not deployed on the source are not added.

All exported image layers (including deleted lower-layer files) are checked for
prohibited application data. Image config IDs and uncompressed layer hashes are
verified against Docker-save metadata. An existing image containing prohibited
data cannot be sanitized without changing the image, so the build **fails** and
explains which image/path needs a separately approved clean replacement.
The builder never repairs/rebuilds production images itself. This structural
audit is not a forensic guarantee against deliberately concealed secrets.

Compose is validated without starting containers. All files receive SHA-256
checksums; the compressed archive is read back and each payload verified before
publication. Each successful release gets a unique timestamped filename and
checksum under `dist/`. Existing archives are never replaced/deleted. A lock
prevents concurrent builds. Only the current invocation's private temporary
directory is removed on normal completion/failure; SIGKILL remnants are left
untouched rather than risking unrelated data deletion.

## Transfer and install

Transfer the `.tar.gz` and `.sha256`, run `sha256sum -c ARCHIVE.sha256`, extract,
enter the distribution and run `./install.sh`. The installer, **on the new host
only**, loads images, creates an isolated random `mice-offline-*` project, fresh
volumes and credentials, applies migrations, restores configuration, and starts
the existing MICE architecture. It never reuses source volume names or passwords.
Do not run installation scripts against the source deployment.

Open `http://127.0.0.1:18080`; generated administrator password is in private `.env`.
Docker/Compose, POSIX shell and coreutils must already exist. Plan disk space for
both archive and extracted images, and model inference RAM. `start.sh`, `stop.sh`
and `verify.sh` target only the isolated destination project. The source build
does not test a clean-host installation: that requires a separate host/daemon.

Application networks have no egress; only frontend joins the publishing edge
network. Model libraries are explicitly offline. External integrations require
separate destination-side configuration and are excluded from the fixture.

## Developer checks

```sh
python3 -m unittest discover -s offline -p test_bundle.py -v
```

Generated bundles and exported configuration must never be committed to Git.