# Converter-only investigation — 2026-11-30

## Superseded experiment — stable-only policy

The Sid experiment below is historical evidence only and is rejected.
`converter/Dockerfile.sid` has been removed. Do not build, export, or promote
the historical Sid candidate. Only supported stable OS and component releases
are permitted; Debian 13 remains the primary target.

The stable candidate removes pip, which is unused by the standard-library
broker (six baseline pip findings). This does not address libxml2 yet.
A simulated GnuPG purge would remove LibreOffice Writer/Calc/Impress and
libpoppler; it was rejected without executing removal. Evidence:
`/home/user/mice-local-artifacts/audit-20261130/converter-purge-simulation.log`.

Not a release approval. Production compose and the stable converter Dockerfile
are unchanged. No scanner exclusions were introduced.

## Baseline

`mice-security-pr50-converter:trixie`: 620 raw Trivy findings across 113
binary packages: Critical 1, High 86, Medium 220, Low 284, Unknown 29.
Complete per-package/version/ID grouping is retained outside Git in
`/home/user/mice-local-artifacts/audit-20261130/converter-grouped.json`.

## Experimental candidate

`converter/Dockerfile.sid` is an evaluation-only alternative, not a replacement
for the stable Dockerfile. It installs a coherent Debian Sid dependency closure
instead of mixing Sid libraries into Trixie. Installed versions:

- LibreOffice: `4:26.8.3.1-3+b1` (upstream 26.8.3.1).
- libxml2-16: `2.15.4+dfsg-1+b1`.
- Python: `3.14.8-1` (distribution Python, no pip environment).

Image identifier observed by Docker and Trivy:
`sha256:47b5c88983fd0149dc2a46f7161fd118eefc69068b21cfb073653309752838a3`.
Docker inspect reports 264353421 bytes; Trivy reports 704924160 bytes.
These are different size representations, not an export archive checksum.

Both precise and comprehensive Trivy scans report zero findings for 290
packages. **Do not present this as zero vulnerabilities.** Trivy identifies
the distribution as `forky/sid`; direct comparison with the Debian Security
Tracker finds 156 open source-package/CVE-or-TEMP records. Some affect optional
executables or specific APIs absent from the conversion path; others require
further investigation. Source-level records must also be checked against
installed versions before asserting applicability.

CVE-2026-6653 is fixed upstream since libxml2 2.11.0 and marked fixed for Sid
by Debian. The candidate's 2.15.4 is newer, but this does not establish that
all other XML vulnerabilities are fixed. In particular, the tracker contains
CVE-2026-137067/68/69/72/73/74/75/82 for reader reset/reuse operations in
libxml2 through 2.15.4. CVE-2025-71436 in Raptor and new Expat reports also
require reachability/patch investigation. No claim of zero applicable High
is made.

Official reference pages:

- https://security-tracker.debian.org/tracker/CVE-2026-6653
- https://security-tracker.debian.org/tracker/data/json
- https://www.libreoffice.org/download/download-libreoffice/

## Tests executed

`tests/test_converter_validation.py`: **4 passed**.

`converter/test_functional.py` passed on the original Trixie image and the Sid
candidate: DOC, DOCX, XLS, XLSX, PPT and PPTX were generated from synthetic flat
ODF documents, submitted through the real HTTP broker, and returned nonempty
PDF files with header and EOF markers. This is a smoke test, not visual fidelity
validation or an independent Microsoft Office compatibility corpus.

Both tests used a disposable network-disabled container with read-only rootfs,
512 MiB noexec/nosuid tmpfs, all capabilities dropped, no-new-privileges,
128 PID limit, 1 GiB memory limit and one CPU. The test explicitly verifies UID
10001, effective capabilities zero, NoNewPrivs and inability to write /service.
Seven invalid format/content requests returned 422. Existing macro-disabling
profile, fresh per-request profile, input validation and time/size limits in
server.py were not changed. Macro execution and external-link behavior still
need dedicated malicious-document regression tests.

## Evidence and outstanding work

Evidence directory: `/home/user/mice-local-artifacts/audit-20261130/`:
`converter-sid-build.log`, `converter-sid-trivy.json`,
`converter-sid-comprehensive.json`, `converter-sid-functional.log`,
`converter-baseline-functional.log`, `converter-validation-tests.log`,
`debian-security-tracker.json`, `converter-sid-open-tracker.json`.

Duplicate terminal submissions caused a test-container-name conflict and a
Trivy cache contention message. Successful functional output and complete JSON
reports exist, but exit files overwritten by duplicate invocations must not be
used as the sole evidence. Comprehensive scan completed with exit zero.

Candidate is **not final**: audit all open records, build required fixes,
evaluate component removal using reverse dependencies and runtime loading,
repeat security tests and AppScreener. No packages have yet been deliberately
purged, because removing CUPS/GStreamer/GnuPG dependencies without testing
would risk conversion or embedded-content behavior.

For evaluation only, export the candidate (not yet executed):

```sh
docker image save -o /home/user/mice-local-artifacts/converter-sid-evaluation.tar mice-security-pr50-converter:sid
sha256sum /home/user/mice-local-artifacts/converter-sid-evaluation.tar
```

An archive SHA-256 must be calculated after export; the image identifier above
is not a substitute for it. Rolling Sid repositories also mean the Dockerfile
does not yet provide reproducibility of the package closure.