# Ubuntu 26.04 converter alternative

Validated on 2026-11-30, linux/amd64, against PR #50 commit b2af88c.
The default Dockerfile and application code are unchanged.

## Build and dependencies

`Dockerfile.ubuntu` uses the official Ubuntu 26.04 image and signed Ubuntu
`resolute`, `resolute-updates`, and `resolute-security` main/universe pockets.
No proposed, backports, PPA, Debian, pip, or locally rebuilt packages are used.
All available system upgrades are applied with `dist-upgrade`.
Python is the distribution standard-library runtime (no pip or third-party Python
dependencies). Writer, Calc and Impress use Ubuntu's `-nogui` packages with
`--no-install-recommends`; DejaVu fonts retain the existing font coverage.
Java and GUI frontends are not installed.

Reproduce from the repository root with `sh converter/compare-ubuntu.sh`.
This builds both images, runs the existing functional test, records package
inventories/image metadata and performs **default Trivy image scanning**, including
vulnerabilities and secrets. No severity filters or ignore-unfixed flags are used.

## Results

| Metric | Ubuntu 26.04 | Debian 13 (existing Dockerfile, rebuilt) |
| --- | ---: | ---: |
| Docker image inspect Size (bytes) | 238697328 | 230574697 |
| Docker image ls SIZE (local engine display) | 894 MB | 873 MB |
| Installed dpkg packages | 248 | 273 |
| CRITICAL | 0 | 1 |
| HIGH | 0 | 86 |
| MEDIUM | 94 | 215 |
| LOW | 17 | 283 |
| UNKNOWN | 0 | 29 |
| Total vulnerability findings | 111 | 614 |
| DOC/DOCX/XLS/XLSX/PPT/PPTX to PDF | 6/6 passed | 6/6 passed |
| Invalid requests rejected | 7/7 | 7/7 |

Sizes are the Docker engine's `image inspect .Size` metric, not registry transfer
size, exported tar size or rootfs `du`. The local containerd-backed engine reports
a different aggregate in `docker image ls`; that display is recorded separately
above (Ubuntu +21 MB, approximately +2.4%). Ubuntu is 8,122,631 bytes (3.52%) larger
by this metric, with 25 fewer dpkg packages (9.16%). Debian's Python runtime comes
from the official Python image and is not counted as a dpkg package; inventories
therefore do not measure every runtime component.

Both tests passed with UID/GID 10001, no capabilities, no-new-privileges,
read-only rootfs, isolated networking and writable noexec/nosuid tmpfs.
The HTTP API, validation, macro restrictions, subprocess timeout and output/input
limits remain the same because the broker source is copied unchanged.
Deployment/Compose isolation settings were not modified.

The tests generate synthetic Office files using LibreOffice and validate PDF
headers/trailers via the HTTP API. They are smoke tests, not an independent
document compatibility corpus or a visual/layout fidelity comparison.

Trivy 0.76.2, vulnerability DB UpdatedAt 2026-11-30T07:04:32.377828278Z.
Full raw JSON, summaries, inventories, image metadata and execution logs are in
`ubuntu-results/`. Findings count package/version/CVE occurrences, not unique CVEs.
Vendor advisory coverage and severity differ across distributions: fewer findings
are not proof that all vulnerabilities are absent. Ubuntu still has 111 findings.
The comparison uses the unchanged Debian Dockerfile, not the experimental
libxml2-backport image already present in this PR.

Host-side pytest tests could not be run because pytest is not installed in the
host Python environment. The complete container functional tests passed on both
images; shell syntax and git whitespace checks also passed.