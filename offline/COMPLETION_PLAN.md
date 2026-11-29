# Minimal completion plan — working host, 2026-11-29

## Diagnosis (read-only investigation)

The daemon uses containerd's overlayfs image store. Both the old configuration
IDs AND the per-container `ImageManifestDescriptor.digest` fail image inspect.
Therefore this is not merely an OCI/config-ID naming mismatch. Local `latest`
tags moved during the earlier Compose build; containers were not recreated.
Their existing snapshots remain usable while the old image records are no longer
exportable. Tag replacement explains the version divergence; the exact event
that removed old records cannot be proved without historical daemon logs.
No prune/delete action is inferred or performed by this PR.

| Service(s) | Running ID prefix | Current local tag / ID prefix | Content comparison |
|---|---|---|---|
| web | 217971098e47 | mice-runtime:latest / 217971098e47 | 234 Python files match working source |
| workers + migrate | 35a22e1d619d, unavailable | mice-runtime:latest / 217971098e47 | running ingestion differs only in records/trainer_views.py among 234 Python files |
| frontend | 5f634e5114e8, unavailable | mice-web:latest / 72d64b71097c | all 20 static files + nginx config match running frontend and source |
| parser | 31e10d672c63, unavailable | mice-parser:latest / 40506a95f2cf | 43 running app Python files match source; 44 local copied files match source |
| converter | bd47f55a2d34, unavailable | mice-converter:latest / 11cf44d3c60b | both service source files match running converter and source |
| neural | 845eb6178404 | mice-neural:latest / 845eb6178404 | old runtime ancestor includes benchmark snapshot; 234 Python files differ only in trainer_views.py |
| ocr-parser | 38b2a6f411a2 | mice-ocr:latest / 38b2a6f411a2 | 44 copied source files match working source; no prohibited application data found |

Source equality is NOT whole-image equality: dependencies, base layers, entrypoint
and image metadata can differ. No versions are silently substituted.

## Preferred solution: no production restart

1. Prepare a minimal context from the **working RC2 source**, not the older PR #40
   application tree. Include local PR #43 trainer fix and RC2 migrations/rulepacks.
   `python3 offline/prepare_clean_context.py --project mice` does this without
   changing Docker. It pins donor/base IDs, hashes each copied file in BUILD.json,
   excludes testing/trainer data, and prints (does not execute) exact commands.
2. Create **two new final images**, using the printed commands and unique
   `mice-offline-*` tags. They use a clean existing uv/Python base and copy only
   `/app/.venv` from existing donors, plus the filtered working application source.
   This is a new final rootfs lineage, not `FROM dirty-image; RUN rm ...`.
   Runtime donor: `217971098e47…`; neural donor: `845eb6178404…`.
   No pip/uv/apt command, network, model download, Torch/CUDA rebuild or OCR rebuild
   is required. Installed libraries (including library dataset APIs) are runtime
   dependencies, not MICE training datasets. Do not copy donor /root caches.
3. Reuse pinned local parser `40506a95f2cf…`, frontend `72d64b71097c…`, converter
   `11cf44d3c60b…`, OCR `38b2a6f411a2…`, PostgreSQL `b513c48566e4…`, RabbitMQ
   `a3afd4d8dcae…`. Full image IDs come from local inspect, never manually expanded
   prefixes. Parser/frontend/converter are explicit release replacements for old
   running versions, not claims of identity. No training image/service is needed.
4. Audit all final image/layer hashes and prohibited application files. Check that
   the clean neural image imports existing installed dependencies in an isolated
   `--network none --read-only` validation container without production mounts or
   DB access. This step is not yet executed. Verify native dependency compatibility
   of the copied venv; fail rather than install/download missing libraries.
5. Write a reviewed image-plan JSON: each changed service maps to exactly
   `{from: deployed full ID, to: chosen full local ID, reason: explanation}`.
   Runtime replacement applies to web, workers and stopped migrate; neural to
   neural; parser/frontend/converter to their selected local images. Export with
   `./offline/build.sh --project mice --image-plan /absolute/path/selection.json`.
   Every substitution is printed and embedded in manifest.json. Production
   containers are inspected/exported only; their images are never changed.
6. Finish archive checksum/readback and model checks, then install on a separate
   offline test daemon/host (not this working project). Report size/SHA only after
   success. Keep PR draft until clean image builds and full install are verified.

The two image-build commands were prepared, **not executed** during this planning
task. No production tags, images, containers, DB, settings or volumes were changed.

## Optional later production alignment (not needed for distribution)

Only after separate approval: record old/new full IDs, retain a recoverable old
image archive or validated replacement rollback images, validate the new images
in isolation, then use a pinned Compose override and `up -d --no-deps --no-build`
for an explicitly enumerated service batch. Do not use broad `up`, `--build`,
`pull`, `down`, `prune`, `run migrate`, or a migrate service target. Keep database,
broker and OCR untouched. Missing old image records make rollback-by-old-ID
unavailable today, so production alignment must not precede a rollback plan.

**Production restart is not required to complete the offline distribution.**

## Dockerfile fixes

Root Dockerfile no longer copies benchmark config or entire scripts tree; context
filters exclude test-data, Trainer/datasets, reports, archives, caches and tests.
Converter has its own allowlist because its build context is a subdirectory.
Historical RU2 restoration still accepts an explicit snapshot, but reports a clear
error when its development-only default file is absent. Normal startup and the
offline DB fixture import do not depend on that benchmark file. This same guard
should be ported to the working source before a future normal production rebuild;
the offline builder does not modify working source files.