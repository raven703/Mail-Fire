# Working-host validation, 2026-11-29

Status: **blocked; no distributable published**. Not a certified clean-host install.

Follow-up preparation: see `COMPLETION_PLAN.md`. Both OCI descriptor digests and
old image IDs were checked; neither resolves for the four old versions. Six local
application images were saved/read without mutating Docker, and their layers
scanned. Parser, frontend, converter and OCR have no prohibited MICE application
data; runtime and neural share the benchmark snapshot ancestor. Dependency package
APIs named datasets are not treated as customer/trainer datasets. Thirteen safety
tests now pass. A filtered working-source context and pinned build commands have
been generated; no clean image build or production restart has been performed.

Source: Compose project `mice`, `/home/user/Mice/mice-rc2/source`.
Discovery found 19 services. Read-only configuration export found 202 allowed
objects and five selected inference models. Bounded binary transfer completed;
the working web remained running/healthy with restart count zero.

Eight standard-library unit tests pass, Python compilation and shell syntax checks
pass. `git diff --check` passes. Docker image/tag inventories and container IDs /
start times were unchanged by validation. No builds, pulls, migrations, pruning,
service restarts, image tags, volume copies or database writes were performed.

## Blocking source inventory

Four deployed image IDs cannot be inspected/saved by the current Docker daemon:

- `5f634e5114e8…`: frontend
- `35a22e1d619d…`: ingestion/detection/beat/policy/publisher/analysis/ocr/
  extraction/maintenance/notifications/migrate
- `31e10d672c63…`: parser
- `bd47f55a2d34…`: converter

Running containers referencing an image do not guarantee the image is still
exportable. Current mutable tags must not silently substitute other versions.
The final builder fails during preflight before exporting configuration.

An independent read-only save/audit of the existing web runtime also identifies
`app/test-data/results-benchmark350-20261123/config.json` in an image layer.
`Dockerfile.django` explicitly copies that file. The strict no-testing-results
requirement therefore cannot currently be met by exporting this image unchanged.
The audit supports compressed OCI layers and legacy uncompressed Docker layers.

Resolution requires separately approved restoration of exact missing images and
a decision about the benchmark configuration baked into runtime images. This PR
does not rebuild, sanitize or alter those production images. No archive size or
SHA-256 can be reported because publishing an incomplete/prohibited bundle is
intentionally refused.

## Remaining scope before release certification

Run the builder through full image export/audit and final archive readback after
the source inventory is corrected. Test installation on a separate offline Docker
host. Broader model-mount formats, deduplication between mounted weights and image
layers, and runtime completeness of optional Horizon/semantic/OCR checkpoints need
additional fixtures and end-to-end validation; they are not certified by the
current eight safety tests. The implementation must remain draft until then.