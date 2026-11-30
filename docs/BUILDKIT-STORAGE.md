# Build cache and protected artifacts

The active host uses the Docker driver (BuildKit v0.31.1). Its existing GC
policy permits approximately 750 GiB, so it does not enforce a 20 GB budget.

## Protection gate before pruning

Keep model assets and package caches outside BuildKit. On the remediation
host the protected directory is `/home/user/mice-local-artifacts`.
Existing images and the offline distribution must also remain intact.
Do not treat installed site-packages as portable wheels, and do not copy
native libraries from Bookworm into a Trixie runtime.

Before pruning, verify the SHA256SUMS for extracted artifacts and perform
installation tests with `--network=none` and `uv pip install --offline`.
Test a fresh virtual environment, not an already satisfied installation.
An isolated `--no-deps` test establishes availability of that package only,
not completeness or compatibility of its dependency closure.

Only after the protection gate succeeds, use the selected builder's prune
command with `--max-used-space 20GB`. This is not image, container or volume
pruning. Retain the before/after verbose cache inventories. If dependencies
exist only in old build records, preserve them before deleting those records.

## Persistent GC

`config/docker-daemon-gc.json` contains a validated Docker-driver GC fragment.
Merge its `builder` section into the host's daemon configuration; do not
overwrite unrelated settings. Applying it needs administrative access and
must not restart the working environment without an approved maintenance
window. Merely committing this fragment does not activate the policy.

## Builds

All Python installation instructions use the same persistent uv cache mount.
The base runtime/parser set `UV_LINK_MODE=copy` so virtual environments do not
depend on removable cache files. Cache contents are not committed into new
installation layers. Existing images still contain their historical caches;
deleting them in a later Dockerfile layer would not reclaim those bytes.

Build heavy images sequentially, never with global `--no-cache`. Check free
space before and after each build. Python dependency locks precede application
COPY instructions in runtime/parser. Training/neural currently inherit the
application runtime, so application changes can still invalidate descendant
installation layers in the original Dockerfiles. Training/neural/OCR now use
dependency-only stages that copy only `/app/.venv` from their parent context,
not its application files. Final stages inherit the application image and copy
the completed environment. Validate cache hits on a source-only change before
claiming this behavior is verified in production builds.

Model downloads in OCR/semantic preparation must be replaced by verified local
artifact inputs before rebuilding those targets under the no-download policy.