# Neural / Semantic Ubuntu alternatives — PR #50

## Final results (2026-11-30, identical frozen Trivy DB)

| Image | Critical | High | Medium | Low | Unknown | Total | Docker displayed size |
|---|---:|---:|---:|---:|---:|---:|---|
| Neural original | 9 | 134 | 208 | 150 | 22 | 523 | 9.81 GB |
| Neural Ubuntu | 0 | 0 | 49 | 5 | 0 | 54 | 9.73 GB |
| Semantic constructed Bookworm control | 9 | 134 | 208 | 150 | 22 | 523 | 1.21 GB |
| Semantic Ubuntu | 0 | 0 | 49 | 5 | 0 | 54 | 1.21 GB |

Both candidates: 98 installed system packages; Neural 118 and Semantic 62
Python distributions. Original controls: 105 system packages. All **54 remaining
findings per image have no FixedVersion** in the frozen DB. Exact CVEs, package
versions, vendor status and targets are in remaining-findings.json; no
suppression/private patch. AppScreener unavailable.

Real CPU inference, model hashes and MICE API output comparisons pass for both:
unchanged model hashes, numeric tolerance 1e-6 (observed samples/scores agree).
Both variants of both images pass uv pip check and Django system checks. Four
previously accepted image IDs remain unchanged. Baselines/candidates preserved.
GPU unavailable and explicitly skipped. Final vulnerability scans succeeded;
earlier full-scanner attempts exceeded the default timeout or were cancelled.

Docker's displayed size differs from compressed image-inspect Size on this
containerd backend; raw byte sizes are also saved, not mixed with display sizes.

Starting point a69de16. Both alternatives derive from the accepted immutable
Runtime candidate (5c8b7501f3f0), preserving official CPython 3.12 ABI and its
Python dependency closure. They add official Ubuntu stable libgomp1 and apply
official release/updates/security repository upgrades, with no custom system
builds, patches or testing repositories. Builds are sequential.

## Dependency reuse

Neural copies its local original venv and overlays the accepted Runtime venv,
removing duplicate dist-info first. Only the small pinned updates in
requirements.ubuntu.lock are installed, using --no-deps and --only-binary.
uv pip check is mandatory. PyTorch 2.15.0+cu132, CUDA 13.2, all CUDA/NVIDIA
distributions, Transformers 5.23.0, SentenceTransformers 6.3.0, SetFit 1.2.0,
datasets, scipy and scikit-learn versions remain unchanged.

Runtime's accepted numpy 2.5.5 closure replaces the older common numpy 2.4.6,
avoiding duplicate shared dependencies; native inference is tested afterwards.
Lightweight updates include filelock, YAML, Pydantic/core, regex, packaging,
charset-normalizer, typer, cloudpickle, narwhals and annotated-doc. mpmath 1.4.1
was rejected by uv pip check because retained SymPy requires <1.4; 1.3.0 remains.
No major Django/dateutil/HuggingFace-Hub upgrade or ML stack upgrade is forced.

## Baselines and models

Neural baseline is the preserved local deployed image, tagged
mice-security-pr50-neural:original. No Semantic image was present locally.
Semantic's **constructed local Bookworm control**, not a claimed deployed image,
uses the preserved original Runtime plus installed semantic packages from
/home/user/Mice/.venv and the already-cached MiniLM model. prepare-local-seed.py
copies the exact closure without resolution/network. Dockerfile.seed copies it
into a separate control image. No existing environment/cache is modified.
The Ubuntu Semantic image reuses that control's packages/model and overlays the
same accepted Runtime closure. FastEmbed 0.9.1, ONNX Runtime 1.32.0, tokenizers,
model revisions and all weight bytes remain unchanged.

Neural models are not embedded in the existing image: tests mount the local
RuBERT-tiny2/SentenceTransformer snapshot read-only. Current application code is
mounted read-only on **both** baselines during API comparisons, because the
older deployed Neural image predates app.ml_engines. Candidates contain the
accepted Runtime application source. No production DB/broker connections,
models, source, Compose or production image tags are changed.

## Real inference scope

Tests run with network none, nonroot UID 10001, read-only root, no capabilities,
no-new-privileges, PID/memory/CPU limits and bounded noexec/nosuid tmpfs. Python
socket connections/DNS are also rejected while loading/encoding.

Neural loads the real local encoder/tokenizer and computes hidden states and
312-dimensional SentenceTransformer embeddings. It exercises _scores and the
existing MICE infer_binary artifact API for both RuBERT and SetFit, including
save/reload. The available snapshot is a base encoder, not a trained binary
category classifier: deterministic temporary classifier heads are used strictly
to test inference/serialization/schema. No claim about classifier quality or
validation of unavailable production classifier artifacts is made. Original
weights are neither retrained nor overwritten.

Semantic calls the existing records.semantic.encoder/vectors/chunks API with the
real cached multilingual MiniLM: finite 384-dimensional embeddings, repeatability,
distinct input distinction and model cache reuse. It does not substitute mocks.
No database-dependent search/indexing quality claim follows from this vector API
test. Django checks and installed dependency checks run for both images.

GPU probe with docker --gpus all fails with no known GPU vendor. Torch reports
no available CUDA device. GPU inference is explicitly skipped, not reported as
passing; no host drivers/runtime are installed or changed. Semantic retains the
original CPU ONNX distribution, not an unrequested GPU wheel migration.

## Reproduction

From repository root, build Neural then Semantic, never concurrently:

```sh
docker build -f neural/Dockerfile.ubuntu -t mice-security-pr50-neural:ubuntu26.04 .
/home/user/Mice/.venv/bin/python semantic/prepare-local-seed.py /tmp/pr50-semantic-packages
docker build -f semantic/Dockerfile.seed \
  --build-context semantic_packages=/tmp/pr50-semantic-packages \
  --build-context embedding_models=/home/user/Mice/embedding-models \
  -t mice-security-pr50-semantic:original .
docker build -f semantic/Dockerfile.ubuntu -t mice-security-pr50-semantic:ubuntu26.04 .
sh neural/validate-images.sh
python neural/summarize.py
```

The summary script requires numpy in its execution environment. Full build,
inference, inventory, dependency/system check and unfiltered Trivy vulnerability reports are
saved in each component's ubuntu-results directory. Scans use one frozen DB
with skip-db-update/skip-java-db-update; database SHA256 must remain unchanged.
All four final scans use scanners=vuln (not secret scanning of large CUDA binaries).
Remaining findings retain their actual FixedVersion/status without suppression.
AppScreener remains unavailable. No merge to main.