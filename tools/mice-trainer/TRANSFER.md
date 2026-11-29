# Full research workstation transfer (Trainer + models + experiments)

This replaces the idea of transferring cached scores only. The existing
PR #29 (feature/mice-trainer) remains the Trainer development branch.
PR #42 (test/ru4-hybrid-b500new) contains the RU4 and Horizon research
configuration. Preserve both revisions. Do not merge either PR or alter
the working MICE installation just to transfer a research environment.

The repository is public as of the handoff. Do not put datasets or
checkpoints in Git history, or publish an unencrypted research bundle.
Use encrypted, split GitHub Release assets, and communicate the archive
passphrase separately (not in Git, agent logs, shell history, or release
notes). The passphrase is needed on the destination. Release assets are
not Git LFS and not part of branch history. GitHub allows individual
release files smaller than 2 GiB; the helper splits at 1500 MiB.

## 1. Source workstation: inventory and stage

This step MUST run on the original research PC: the Git repository does
not contain the trained weights, full B500 scores or all local scripts.
Do not start new training to replace missing artifacts. Report missing
items explicitly. Use a fresh staging directory outside all Git checkouts.
Copy only research artifacts, preserving internal directory layout;
materialize any Hugging Face snapshot symlinks as actual files.

Required:
- /home/user/mice-trainer-data/ (including jobs, base_models, output,
  preparation, research, evaluation, datasets, and local research scripts).
- B6000-20261128-five-models: five original native model folders,
  training.json, split/plan/report, models.zip and audit. Verify the
  original archive SHA256
  29f9e63f9bc89d570b0a20492aa89c1707cfc59ee5d383d2ed983401d45deee5
  if unchanged; otherwise stop and investigate.
- Base cointegrated/rubert-tiny2 snapshot, pinned revision
  e8ed3b0c8bbf4fb6984c3de043bf7d2f4e5969ae, with tokenizer, config,
  pooling and actual weights.
- /home/user/horizon-pr39-assets/checkpoint (complete Horizon checkpoint,
  pinned a9a5a24e58c794a0f7532d3de842236435a9ae22, all 30 files,
  including tokenizer/config/weights). Include any other local model
  checkpoints actually used by research, with their provenance.
- /home/user/Mice/Trainer/ synthetic research inputs: B-6000,
  B-500-New, B1000-A-partial-100.zip, and B1000-B if already available.
  Locate originals by inventory rather than assuming exact filenames.
  Do not include an unrelated production mail store/database.
- Complete saved scores, predictions, calibration reports, exact
  configurations, source spans and fragment data from
  evaluation/B500-New, research/RU4-hybrid-iteration1,
  research/RU4-hybrid-iteration2 and evaluation/B1000-A-100.
- Every local script required to reproduce those runs (including score
  generation, normalization, native rule matching, Horizon hypotheses,
  segmentation and joins). Search the research directories and isolated
  worktrees. If any uncommitted script is needed, copy it with its exact
  path/hash; do not overwrite or reset existing worktrees.
- For each code checkout used, record repository URL, exact HEAD,
  branch, git status, and save research-only local patches/untracked
  scripts where needed. Retain the exact previous iteration source revisions.
- Runtime reproducibility: record Python executable/version, OS/architecture,
  pip freeze --all, pip check, actual torch build, CUDA availability,
  GPU name and versions of all native ML/parser dependencies. Preserve
  requirements locks, any local wheels/patches needed to reproduce versions,
  and installation commands. Do not copy a virtualenv as a portable runtime.
  If wheels are unavailable on the destination architecture, report that.
  No external LLM integration.

Suggested staging layout (adapt paths if the original inventory differs):
  mice-trainer-data/
  inputs/Trainer/
  horizon-pr39-assets/checkpoint/
  research-code/
  environment/
  ENVIRONMENT.txt
  TRANSFER-MANIFEST.json

TRANSFER-MANIFEST.json must list each required artifact, its source path,
destination relative path, source revision/hash, and presence/validation
status. Include a mapping of old absolute paths to staged relative paths.
Require all necessary artifacts present before calling the transfer complete.
Check source hashes against copied files. Keep no access tokens, .git
credentials, SSH keys, .env secrets, live database or real mail in staging.
Check disk space for staging, encrypted parts, and an independent restore.

## 2. Source workstation: encrypt, test restore, publish

Fetch latest feature/mice-trainer in a separate checkout. The helper uses
GNU tar, GnuPG, coreutils and Python 3.12+ (tar extraction filter).
Run in a terminal with GPG pinentry; choose a strong passphrase and keep
it out of command arguments and logs.

    bash tools/mice-trainer/transfer_workspace.sh pack /path/to/staging /path/to/new-assets
    bash tools/mice-trainer/transfer_workspace.sh unpack /path/to/new-assets /path/to/verification-restore

Verify the restored file inventory, model archives/checkpoints and manifest.
Only after successful verification, publish a prerelease with an unused
tag (do not overwrite existing release or force-update a tag):

    gh release create mice-trainer-workspace-v1 \
      /path/to/new-assets/SHA256SUMS \
      /path/to/new-assets/mice-trainer-transfer.tar.gpg.part-* \
      --repo raven703/Mail-Fire --target feature/mice-trainer \
      --prerelease --title "MICE Trainer research workspace v1" \
      --notes "Encrypted complete research workstation transfer. See PR #29 transfer guide."

Check the remote asset names/count/sizes with gh release view. Download
the actual remote parts to a separate directory, verify SHA256SUMS, and
report release URL and checksums. Do not claim completion on local pack
alone. Never upload the passphrase. If public release distribution of a
particular artifact is not appropriate even encrypted, use approved
private storage instead; do not silently omit the artifact.

## 3. Destination workstation

Use an isolated clone and the existing branch:

    git clone --branch feature/mice-trainer https://github.com/raven703/Mail-Fire.git Mice-Trainer
    cd Mice-Trainer
    gh release download mice-trainer-workspace-v1 --repo raven703/Mail-Fire --dir /path/to/downloaded-assets
    bash tools/mice-trainer/transfer_workspace.sh unpack /path/to/downloaded-assets /path/to/new-research-workspace

The tag must exist and the passphrase must be supplied separately.
Do not start with the live MICE checkout. Inspect manifest and environment,
restore into new paths, and remap absolute path references in copied job
and research configs without modifying the originals. Create a new
environment from the recorded locks and choose compatible CPU/CUDA
PyTorch for actual destination hardware. Verify versions and pip check.
Use only local weights for inference/training once staged.

Run infrastructure tests (including tests/test_priority_detection.py)
and verify the five trained models load and reproduce known saved
predictions, with unchanged thresholds. Verify Horizon checkpoint loading
and the native rulepack revision. Replay the frozen B500 and B100
results from saved scores first; then reproduce native scores on a fixed
small subset, documenting any numerical differences. No full retraining
or recalibration until the transfer has passed.

For the next experiment, adapt full B500 iteration-2 cached scores to
priority_detection.py's documented JSONL shape. Match features by exact
semantics and ID, not arbitrary name aliases. Keep B100 diagnostic only.
Use a new unseen corpus for a final locked test. All results remain
research-only; no production integration or merge.
