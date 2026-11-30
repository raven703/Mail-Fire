# Historical Ubuntu migration snapshot — superseded for secret scanning

Current scanner, tests and vulnerability results: `../docs/DETECT-SECRETS.md`.
The figures below describe the preserved pre-replacement images, not current candidates.

# OCR-parser Ubuntu 26.04 alternative — PR #50

Validated 2026-11-30 on linux/amd64, starting at 524e7e2. Changes are confined to
`ocr-parser/`. The default OCR Dockerfile, app source, Compose configuration,
accepted parser/converter files and their image IDs are unchanged. No working
MICE service was restarted or redeployed.

## Fast, cache-only Python/model migration

`Dockerfile.ubuntu` derives from the accepted local
`mice-security-pr50-parser:ubuntu26.04` (CPython 3.12.16) and reuses the locally
installed OCR venv and models from `mice-security-pr50-ocr:original`, preserved
from `mice-ocr:latest`. This baseline is the existing Bookworm deployment, not a
fresh rebuild of the PR's Trixie OCR Dockerfile. Exact IDs are in the reports.

The accepted parser venv is overlaid on OCR dependencies, retaining its 19 reviewed
Python updates. Superseded parser distribution metadata is removed before the
overlay to prevent duplicate versions. All 121 installed distributions pass
`uv pip check`. RapidOCR 3.10.0, PaddleOCR 2.10.0, PaddlePaddle 3.3.1, ONNX Runtime
1.32.0, NumPy and OpenCV are retained for compatibility. No Python wheel or model
download, upstream model preparation, private patch or manual system build occurs.

Only required OpenCV runtime libraries (`libgl1`, `libglib2.0-0t64`, dependencies)
are added with `--no-install-recommends`. Available upgrades are applied. The base
inherits signed Ubuntu resolute/release, updates and security main/universe apt
sources; no PPA/backports/proposed repositories. CPython is the official Python
image runtime inherited from parser, not Ubuntu's distribution Python. legacy secret scanner
is inherited unchanged and is not rebuilt.

From the repository root, with the accepted parser and local OCR seed available:

```sh
docker tag mice-ocr:latest mice-security-pr50-ocr:original
sh ocr-parser/compare-ubuntu.sh
```

Do not rebuild or retag the accepted parser/converter. The script starts only
disposable containers, does not use Compose and publishes no ports.

## Results

| Metric | Original OCR-parser | Ubuntu candidate |
| --- | ---: | ---: |
| Docker displayed size | 3.95 GB | 3.53 GB |
| `image inspect .Size` bytes | 950173924 | 841347412 |
| Installed dpkg packages | 149 | 136 |
| Python distributions | 121 | 121 |
| CRITICAL | 12 | 1 |
| HIGH | 190 | 37 |
| MEDIUM | 261 | 81 |
| LOW | 190 | 7 |
| UNKNOWN | 34 | 2 |
| Total package/version/CVE findings | 687 | 128 |
| Secret-scanner findings | 1 | 1 |
| OCR cases | 6 passed | 6 passed |
| Parser regression checks | 17 passed | 17 passed |

Vulnerability findings decreased about 81.4%, dpkg packages 8.7%, Docker displayed
size 10.6%, and the separate inspect size metric 11.5%. These engine metrics are
not rootfs `du` or a registry transfer size. Distribution advisory coverage differs;
counts are not proof that all vulnerabilities are absent.

Trivy 0.76.2 default vulnerability + secret scanning was used without severity,
ignore-unfixed or suppression filters. Both scans used `--skip-db-update` and
`--skip-java-db-update`. Before/after DB SHA256 values match. Version/DB timestamp,
complete reports, inventories and logs are in `ubuntu-results/`.

The secret finding is an unchanged JWT-shaped public sample-image URL in the
scikit-image `_fetchers.py` **docstring**, not an injected MICE credential. It is
retained and disclosed rather than filtered or edited out of the dependency.

## Functional validation / isolation

Both RapidOCR and PaddleOCR are exercised through the existing HTTP `/parse` API:
PNG image, scanned PDF, forced PDF OCR, and provider health. The synthetic input
contains Latin text, Cyrillic text and digits. Assertions check recognizable
numeric/Cyrillic content, ANALYZED status and nonempty OCR blocks/metadata.
All six recognition outputs match the original exactly. Paddle's existing
recognition inaccuracies on the second numeric sequence remain unchanged; this
is a regression smoke test, not an OCR accuracy benchmark.

All 14 model-directory files, including 13 nonempty model artifacts, have identical
SHA256 values across original and candidate. Testing uses network none, so model
downloads are impossible. Full results include the model checksums.

The existing parser's 17-check HTTP regression suite passes on both images with
its previously documented ZIP-native failure explicitly recorded. Containers use
UID 10001, read-only root, no capabilities, no-new-privileges, init, 96 PIDs,
3 GiB memory, two CPUs, noexec/nosuid 256 MiB tmpfs and no network. The subprocess
probe confirms denied sockets, cleared database secret and absent sensitive paths.
Application API, architecture, seccomp rules and resource limits are unchanged.
Unified end-to-end multi-service analysis, GPU/Surya and production document
corpora were not exercised. No AppScreener run is claimed.

## Remaining findings / follow-up

All 38 HIGH/CRITICAL findings are in the inherited legacy secret scanner 8.30.1 binary and its
Go dependencies. Trivy lists fixed internal dependency versions, not an available
new stable legacy secret scanner binary. The parser-stage upstream release check reported
8.30.1 as latest; this migration does not rebuild or patch legacy secret scanner.
The other 55 findings are Ubuntu OS findings with no FixedVersion in the frozen
database. All official apt updates were applied. Every remaining
package/version/CVE/severity/status is preserved in `remaining-findings.json`.

The old `extract_native` ZIP/legacy secret scanner RLIMIT_AS failure is registered separately
as **GitHub issue #51**, with reproduction and acceptance criteria in
`ZIP-NATIVE-ISSUE.md`. No isolation limit is weakened and no fix is bundled here.