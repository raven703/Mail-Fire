# Completed full-detector packaging — 2026-11-29

See VALIDATION.md for the actual full archive, SHA-256 and complete inventory.

Completed: confirmed Horizon upstream checkpoint; one-time authorized download of
FastEmbed dependency wheelhouse and registry-selected ONNX snapshot; separate
networkless semantic image build; unchanged runtime/neural image reuse; native
semantic Compose service; disabled DB detector flags with allowed deployment
gates; image/layer/privacy audit; archive readback/checksums; prior output retained.

Normal release command remains ./offline/build.sh. No application architecture
change or working deployment mutation was made. Local preparation artifacts stay
under dist/semantic-preparation and must be retained for subsequent offline builds.

Recipient next step: manually install/accept on a separate offline Linux amd64
host, upload reference documents and index them, then enable detectors via UI.
No automatic functional tests/inference/trial deployment are authorized here.

## Pending: standard Compose YAML for offline distribution
- Keep JSON only as an internal representation during automatic discovery and transformation.
- Emit a real, human-readable `compose.yaml` at the bundle root instead of `compose.offline.json`; preserve service/image definitions, profiles, mounts, networks, healthchecks, environment interpolation and `pull_policy: never`.
- Update all lifecycle/install/verification scripts, archive checksums, docs and tests to use `compose.yaml` consistently; retain the same project name and `.env` handling.
- Validate that standard `docker compose` commands work from the extracted bundle directory without `-f`, including on Astra Compose 2.27.1. Compare normalized Compose configuration before and after the format change, without exporting resolved secrets. No architecture changes or extra runtime dependencies.

## Required release contract: configured development-to-production transfer

The primary purpose of PR #44 is to deploy the fully configured MICE development installation to an isolated production server, without carrying operational mail data. This supersedes earlier instructions to manually recreate configuration, upload reference documents or enable detectors after installation.

- Export a complete, consistent read-only snapshot of the deployment configuration using an explicit, reviewed allowlist. Include user categories, rules, dictionaries and regexes, policies, detector combinations and thresholds, enabled states, model bindings, trained ML artifacts and tokenizers, reference documents and required index data (or rebuild indexes locally), OCR/semantic/Horizon settings and all other portable system configuration. Preserve IDs and relationships. Include required base model files, image-only compose.yaml, scripts, configuration and bind mounts with portable paths and permissions. Do not silently drop unsupported configuration; report missing dependencies and fail an incomplete release.
- Exclude operational mail and attachments, incidents, comments and investigation history, audit/service logs, processing statistics, job history and queues, caches and temporary runtime data. Do not export the existing database volume wholesale. Do not copy raw training examples or datasets containing operational mail merely to preserve trained weights. Treat exported reference documents and learned artifacts as potentially confidential.
- Install into a clean database using the current migrations, then automatically restore the full portable configuration and trained models, preserving their activation, thresholds and category bindings. No manual category creation, rule setup or model re-import should be necessary. Preserve security controls; if a target lacks a required detector dependency or isolation capability, explicitly report/block activation rather than silently weaken security. Provision production credentials and TLS material separately; do not silently reuse development secrets or accounts. Keep runtime histories and queues empty.
- Reuse the current protected Ubuntu images from the application-image build (PR #57), without dependency downloads, rebuilding heavy layers or changing MICE architecture. Use standard compose.yaml, pull_policy: never and offline startup. Provide one self-contained release archive by default; also support a deployment-only archive (configuration/models/mounts/scripts) when the identical image archive has already been transferred, with image manifest and checksums to verify the pair.
- Installation must be repeatable and project-scoped, refuse destructive restore over an existing production database, and verify configuration completeness and artifact checksums. Acceptance on a clean isolated target: compare exported/restored categories, rules, policies, thresholds, combinations, active model bindings and reference documents; verify required local detector/model availability and empty operational tables. No manual reconfiguration and no external network dependency. Do not mutate the source installation or interrupt training during export.
