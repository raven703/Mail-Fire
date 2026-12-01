# Training and Surya Ubuntu alternatives — PR 50

Completed 2026-12-01 from 365d614, permanent worktree
`/home/user/mice-pr50-ubuntu`. Old worktrees and uncommitted changes retained.
Raw build/test/inventory/Trivy reports: `/home/user/mice-pr50-results` (not Git).

## Comparative Trivy results

Same frozen database SHA256:
`1de0254fd5943ea418a9e03dea896479c6245380cbf4ec070f863a4a28a9da26`.
Full vulnerability scans, no exclusions or ignored unfixed findings.

| Image | Critical | High | Medium | Low | Unknown |
|---|---:|---:|---:|---:|---:|
| Training original | 9 | 134 | 208 | 150 | 22 |
| Training Ubuntu | 0 | 0 | 49 | 5 | 0 |
| Surya original | 13 | 173 | 232 | 154 | 22 |
| Surya Ubuntu | 4 | 39 | 69 | 7 | 0 |

Training: `mice-security-pr50-training:ubuntu26.04`, displayed size 756 MB,
ID `sha256:920890439866efdce5b0e953d027ee7918c8d805af144043f38b1d1aeabc01f6`.
Surya: `mice-security-pr50-surya:ubuntu26.04`, displayed size 5.09 GB,
ID `sha256:b5859540a99136ab712947f52d6dabd8a8295fbec5cdb329129226ed7bd88f4c`.

## Build and reuse

Both derive from the immutable accepted Ubuntu 26.04 Runtime, retaining its
official CPython 3.12. Only official release/updates/security apt packages;
no custom system packages or patches. Local seed virtualenvs reused, no models,
PyTorch or CUDA downloads. Training overlays accepted Runtime dependencies and
updates cloudpickle/narwhals. Surya retains its separate compatible environment
and updates filelock/regex. System libraries come from Ubuntu, not old seeds.
Builds sequential, uv download cache mounted outside final installation layers.
Seed image references pinned to the tested digests after builds.

## Validation

`scripts/validate-training-surya.sh` completed with exit 0. Both baselines and
candidates pass `uv pip check`. Training numerical linear algebra, stateless
text vectorization, cosine similarity, joblib/cloudpickle roundtrips pass and
outputs match baseline. No model fitting/training was run.

Real Surya OCR runs as nonroot, network none, read-only root, dropped capabilities,
no-new-privileges and resource limits. Both recognize `MICE security 12345`.
All 14 model-file hashes match baseline and embedded model lock. Torch CPU
tensor computation passes; torch 2.7.1+cpu retained. No GPU validation claimed.
Tests mount the same local font read-only for a reproducible input image.
Both candidates use Python 3.12. No production DB/broker connections needed.
Six accepted image inspect records compare byte-for-byte unchanged.

## Surya residual release blocker

The candidate is functional, but **not cleared for a zero-Critical/High release**.
43 remaining Critical/High findings: Pillow 38, Torch 1, Transformers 4.
Pillow parses untrusted images and must not be dismissed as unreachable.
Surya 0.14.7 requires Pillow >=10.2,<11 and Transformers >=4.51.2,<4.54;
reported fixes require Pillow 12/13 and Transformers 5.x. Forced upgrades would
violate the supported dependency closure and were not applied. Torch finding
CVE-2026-24747 requires >=2.10.0; replacing the retained heavy CPU wheel needs
separate download approval or a proven compatible local artifact. Local neural
Torch 2.15 CUDA is not a drop-in replacement for this CPU OCR closure.
No claim of CVE non-applicability based solely on a successful OCR smoke test.
Compact exact residual records are in `security-training-surya-summary.json`.

Training's 54 lower-severity findings remain, not suppressed. AppScreener
rescan is still required. Main/production Compose and six accepted images
were not modified. Do not merge before the security acceptance gates pass.

## Reproduce

From the permanent worktree (seed images must exist locally):

```sh
docker build -f training/Dockerfile.ubuntu -t mice-security-pr50-training:ubuntu26.04 .
docker build -f surya/Dockerfile.ubuntu -t mice-security-pr50-surya:ubuntu26.04 .
sh scripts/validate-training-surya.sh
```