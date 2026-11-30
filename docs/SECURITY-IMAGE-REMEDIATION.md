# Container vulnerability remediation

Status: initial candidate; not verified by image builds or AppScreener. Do not deploy or merge before validation.

Goals: minimize all AppScreener findings (target zero); eliminate every applicable Critical/High finding. No scanner exclusions to manufacture a pass. Keep detection behavior and architecture unchanged.

## Candidate changes

Move Python 3.12 runtime, parser and converter to Debian 13; apply available OS upgrades during build. OCR, training, neural and semantic inherit the base changes. PostgreSQL remains major 17, with a Trixie pgvector image; test restore and collation compatibility on a separate database copy. RabbitMQ remains on its current major/minor line pending inspection.

## Required before merge

- Build on a dedicated Linux amd64 host after inventorying local images, model assets, wheels and uv/pip/BuildKit caches. Preserve and reuse these artifacts; do not prune or globally disable caching. Refresh base images and OS packages selectively. Record source commit, image IDs/digests, OS package inventory and SBOM. Check offline builder and all optional profiles for old image references.
- Rebuild Gitleaks with a supported patched Go toolchain and verified dependency versions if upstream artifact still contains vulnerable modules; preserve its detection tests. Review gosu in db and RabbitMQ; update via upstream image or verified rebuilt artifact. Do not remove required components.
- Audit Python locks AND installed wheels including bundled native libraries; update vulnerable dependencies via project lock generation. Scan frontend, training, OCR variants as well as the eight baseline images.
- Run regression tests, OCR and Office conversion, mail ingestion, queue recovery, detector comparison, DB backup/restore and offline installation. Verify no container privilege or network isolation regression. Evaluate extra LibreOffice subprocess confinement with tests.
- Repeat AppScreener with current definitions on every resulting image. Compare raw counts and unique package/version/ID tuples with baseline; deduplicate CVE/BDU only in analysis, not by suppressing findings. For each residual Critical/High, verify vendor advisory and actual reachability; record evidence and disposition. No applicable Critical/High may remain at release. Document any residual lower severity findings and blockers to zero.

No production deployment, data migration, or completed scan is implied by this commit.
