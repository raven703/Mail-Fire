# Historical Ubuntu migration snapshot — superseded for secret scanning

Current scanner, tests and vulnerability results: `../docs/DETECT-SECRETS.md`.
The figures below describe the preserved pre-replacement images, not current candidates.

# Parser: Ubuntu 26.04 alternative (PR #50)

Tested 2026-11-30 on linux/amd64, starting at 2e33eb2. No production service,
Compose configuration, converter file/image or other component was modified.
The accepted converter remains tagged `mice-security-pr50-converter:ubuntu26.04`;
its image ID is recorded in `ubuntu-results/converter-preserved.txt`.

## Candidate and reproduction

`parser/Dockerfile.ubuntu` uses the official Ubuntu 26.04 base and only signed
release/updates/security main/universe apt pockets, with `dist-upgrade` and no
recommended packages. There are no PPAs, backports, custom patches, system package
builds or proposed repositories. libGL, libxcb and GLib are not required by the
parser's tested native dependencies and are not installed. Fonts, libseccomp,
libgomp and CPython's runtime libraries remain. The unowned Ubuntu base-image
`/usr/bin/pebble` service manager is unused by this broker and removed.

To avoid redownloading heavy wheels, CPython **3.12.16 from the official Python
image** is used on Ubuntu, retaining the 3.12 ABI. This is deliberately not Ubuntu's
distribution Python: it permits reusing the existing `/app/.venv` from the local
parser, while replacing its older 3.12.12 interpreter. No Debian apt packages are
copied or installed. Python dependency updates use published binary wheels only;
the existing BuildKit uv cache is reused. No models are downloaded.

The seed is the existing local `mice-parser:latest`, preserved under
`mice-security-pr50-parser:original` (ID in the metadata). **It is the deployed
Bookworm-based image, not a rebuilt PR Trixie Dockerfile**. This makes the baseline
explicit and avoids rebuilding/redownloading dependencies. The original tag and
running MICE are untouched. To reproduce on another host, obtain the same seed
image first, or build an appropriate seed and document the changed baseline.

From the repository root:

```sh
docker tag mice-parser:latest mice-security-pr50-parser:original
sh parser/compare-ubuntu.sh
```

The script does not use Compose or start host-exposed services. An existing Trivy
DB is required. Both default vulnerability + secret scans use `--skip-db-update`
and `--skip-java-db-update`; the before/after DB SHA256 values are checked equal.
Trivy version/DB date, full unfiltered reports, package inventories and logs are
preserved in `ubuntu-results/`.

## Dependency changes

19 Python distributions updated; exact before/after versions are in
`ubuntu-results/python-updates.txt` and the complete candidate closure is pinned in
`requirements.ubuntu.lock`. Updates include lxml 6.2.1, PyMuPDF family 2.2,
pydantic 2.14.4/core 2.50.5, HTTPX 0.29.0, extract-msg 0.58.3 and certifi 2026.11.20.
`uv pip check` passes for all 93 distributions. No installer is shipped in the
candidate runtime.

preshed stays at 3.0.13: presidio-analyzer explicitly requires `<3.0.14`.
Major upgrades of smart-open/srsly/thinc and the heavy NumPy upgrade were deferred
to avoid dependency churn and unnecessary downloads. Existing compatible versions
are retained, not silently removed. legacy secret scanner 8.30.1 is reused: the upstream stable
release API still reports it as latest (snapshot saved).

## Results

| Metric | Original parser | Ubuntu candidate |
| --- | ---: | ---: |
| `docker image ls` size | 1.49 GB | 1.11 GB |
| `docker image inspect .Size` bytes | 383967224 | 291957318 |
| Installed dpkg packages | 149 | 99 |
| Python distributions | 93 | 93 |
| CRITICAL | 12 | 1 |
| HIGH | 190 | 37 |
| MEDIUM | 261 | 80 |
| LOW | 190 | 7 |
| UNKNOWN | 34 | 2 |
| Total package/version/CVE findings | 687 | 127 |
| Secrets | 0 | 0 |

Findings decreased by 81.5%, installed system packages by 33.6%. Docker's displayed
aggregate size decreased by about 25.5%; inspect's distinct engine metric decreased
by 24.0%. Neither is a rootfs `du` or a promise about registry transfer bytes.
Cross-distribution advisory coverage/severity differs; counts are not proof of
absence of vulnerabilities. AppScreener was unavailable and was not run.

## Functional validation and isolation

Both images pass the same **17 HTTP/container checks**: health, TXT/HTML/DOCX/XLSX/
PPTX/PDF native extraction, regular extraction, ZIP extraction, PDF preview,
EML with attachment, detection, YARA/legacy secret scanner scanning, traversal rejection,
invalid-input rejection and isolation. Existing core/sandbox pytest tests also
pass on the existing host venv: **13 passed** (host tests are supplementary, not
tests of the candidate interpreter).

Disposable tests use UID 10001, network none, read-only root, no capabilities,
no-new-privileges, noexec/nosuid 256 MiB tmpfs, 96 PIDs, init, 3 GiB memory and two
CPUs. The real subprocess probe confirms denied sockets, stripped database secret
and absent sensitive mounts. Application source, HTTP protocol, admission limits,
resource limits, seccomp and unified-analysis architecture are unchanged.

**Known pre-existing functional failure on both images:** `extract_native` of a
ZIP containing text returns FAILED/RuntimeError because nested legacy secret scanner runs under
that operation's 3 GiB address-space limit. Regular `extract` ZIP and direct `scan`
work (8 GiB address-space limit). The regression script explicitly records this
failure rather than reporting full functional success. No limit was relaxed to
hide it. Unified-analysis end-to-end orchestration and MSG/legacy Office real-file
corpora were not exercised; no external OCR/ML service or model was downloaded.
The headless Python donor's optional tkinter extension has no Tcl/Tk libraries,
as in the official slim donor; parser does not use GUI functionality.

## Remaining vulnerabilities / official fixes

All **38 HIGH/CRITICAL findings** are in the unchanged upstream legacy secret scanner binary:
its Go standard library and embedded modules. Trivy reports fixed Go/module
versions, but these are **not an available updated official legacy secret scanner executable**.
The latest stable upstream release is still 8.30.1; no private rebuild/patch is
made. CRITICAL includes CVE-2025-68121. These findings are retained in full.

The remaining **54 Ubuntu OS findings** have no FixedVersion in this DB snapshot.
All available official apt updates were applied. Exact package/version/CVE/status
rows for every remaining finding are documented in
`ubuntu-results/remaining-findings.json`; no findings were suppressed or marked
fixed without an official artifact. Recheck after upstream legacy secret scanner releases and
Ubuntu security updates become available.