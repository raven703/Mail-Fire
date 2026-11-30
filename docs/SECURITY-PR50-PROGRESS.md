# PR 50 execution evidence — 2026-11-30

## Disk reclamation (executed)

Initial BuildKit inventory: 72.79 GB total, 71.6 GB private.
First prune: `docker buildx prune --force --max-used-space 10GB`, exit 0,
reported 61.12 GB reclaimed. Remaining total 11.84 GB.
Second prune: `docker buildx prune --force --max-used-space 8GB`, exit 0,
reported 2.096 GB reclaimed. Remaining total **9.747 GB**, private 8.557 GB,
shared 1.189 GB, reclaimable 5.286 GB. Measurements precede subsequent builds.
Filesystem after first prune: 135 GB used, 822 GB available (rounded).

Protected artifacts: `/home/user/mice-local-artifacts`. Neural/OCR/Surya
extraction and SHA256 verification completed (`/tmp/mice-preserve.log`: COMPLETE).
90 identical files >=1 MiB were hardlinked after SHA256, size and mode checks,
reclaiming 513,023,845 bytes without removing artifact paths.
Removed 14 exited `horizon-pr39-*` test containers, without volume deletion,
and their unneeded `horizon-pr39-neural:validation` and
`horizon-pr39-runtime:validation` images. Working and offline installations
were not stopped or updated. No system-wide prune was used.

## Offline execution

Fresh neural virtualenv: all 118 installed packages resolved and installed
using `uv --offline`, with Docker network disabled and without `--no-deps`.
Torch import and tensor arithmetic passed: torch 2.15.0+cu132, CUDA 13.2.
NVIDIA dependencies installed. GPU device execution not tested (no GPU passed).

Fresh OCR virtualenv: 121 packages installed offline. Imports of Paddle,
OpenCV and RapidOCR and Paddle tensor arithmetic passed (3.3.1 / 5.1.0).
Surya full offline installation initially blocked by missing Jinja2 metadata;
local-cache repair/retests must pass before rebuilding Surya. No models or
heavy packages were downloaded.

## Actual remediation build

Built `mice-security-pr50-converter:trixie` successfully with refreshed base
and Debian 13 security packages. Image ID:
`sha256:ab13c50ded5872044f5cacc8c0918950f1c28c77e712c53a644eca9d70f1fe6f`.
Office ZIP validation and headless LibreOffice PDF conversion passed in a
network-disabled, read-only container as the image's non-root user.
Pytest unavailable in both host and existing neural environment; do not report
the pytest suite as passed. Full application regression remains outstanding.

Trivy 0.76.2 installed with release-asset SHA256 verification. Vulnerability DB
downloaded. First old-image scan timed out; retried with 20-minute timeout.
New-image SBOM generated under protected `tests/`; vulnerability counts must
be taken from completed JSON scans, not inferred from the OS upgrade.
AppScreener rescan and CVE/BDU applicability analysis remain mandatory.

Completed Trivy comparison (same downloaded database, no exclusions):

| Severity | Old converter | Trixie converter |
|---|---:|---:|
| Critical | 4 | 1 |
| High | 154 | 86 |
| Medium | 493 | 220 |
| Low | 292 | 284 |
| Unknown | 400 | 29 |

No remaining Critical/High entry has a FixedVersion in this Trivy report.
Remaining Critical: CVE-2026-6653 in libxml2
`2.12.7+dfsg+really2.9.14-2.1+deb13u3`; do not dismiss XML input reachability
in an Office converter. Requires vendor analysis/fix, not scanner suppression.
Final observed BuildKit usage after cleanup/build/export settled to 4.283 GB
(4.022 GB private, 261.3 MB shared, 0 B reclaimable).