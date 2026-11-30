# libxml2 CVE-2026-6653 backport

The patch is copied unchanged from Canonical's stable Ubuntu 24.04 source
package `libxml2_2.9.14+dfsg-1.3ubuntu3.8.debian.tar.xz`, downloaded from
Launchpad's primary source archive. Ubuntu lists this version as fixing
CVE-2026-6653. This is the distribution-adapted backport of GNOME commit
463bbeeca1805b5c4828f50d0fefc4eebaf620df, not a newer libxml2 ABI.

Patch SHA-256:
`6c2b8a7b6fa470efcb1854e5c73bd7e1ae1663d8b111e27ce9232bbc1fe44f54`.

The unadapted upstream patch failed against Debian's patched source and was
not used. The Canonical backport applied with zero fuzz; the Debian binary
package build completed without disabling package tests.

Build packages from the repository root:

```sh
docker build -f converter/Dockerfile.libxml2-build --target packages --output type=local,dest=/home/user/mice-local-artifacts/libxml2-backport converter
docker build -f converter/Dockerfile.patched --build-context converter_base=docker-image://mice-security-pr50-converter:stable --build-context patched_packages=/home/user/mice-local-artifacts/libxml2-backport -t mice-security-pr50-converter:libxml2-backport converter
```

Installed package version: `2.12.7+dfsg+really2.9.14-2.1+deb13u3+mice11`.
This is an honest local Debian revision, not an assertion of an upstream
version update. The `dch --local +mice1` command generated this suffix.

Package SHA-256:
`3bbae61c9134c92776edc09c8e5aaf89d986f39afcf948ba9724930a307e5261`.

The patched image passed all six HTTP conversion smoke tests and seven invalid
input checks under network-none, read-only rootfs, UID 10001, no capabilities,
no-new-privileges, bounded tmpfs/memory/PIDs/CPU. This establishes smoke-test
compatibility with Debian LibreOffice, not exhaustive ABI or visual fidelity.

Trivy still reports the CVE because its Debian advisory does not recognize
this local revision as a vendor fixed version. Do not suppress it or change
package metadata to fake a pass. Preserve the patch and binary provenance for
AppScreener review; a dedicated CVE reproducer remains outstanding.

Evidence: `/home/user/mice-local-artifacts/audit-20261130/`.
`libxml2-backport-build.log`, `converter-patched-build.log`,
`converter-patched-functional.log`, `converter-patched-trivy.json`.

Baseline after removing pip and patched image both scan as:
Critical 1, High 86, Medium 215, Low 283, Unknown 29 (614 total).
The original 620 findings included six pip findings now removed.

High findings by source package (raw records, not unique CVEs):

| Source | Count |
|---|---:|
| util-linux | 36 |
| gnupg2 | 7 |
| openssl | 6 |
| libxml2 | 6 |
| curl | 4 |
| expat | 4 |
| ncurses | 4 |
| sqlite3 | 3 |
| libx11 | 3 |
| cups | 2 |
| gst-plugins-base1.0 | 2 |
| systemd | 2 |
| tiff | 2 |
| acl | 1 |
| gstreamer1.0 | 1 |
| raptor2 | 1 |
| libxrender | 1 |
| perl | 1 |

These High records are not yet remediated or individually adjudicated.
The image is a tested remediation candidate, not release approval.