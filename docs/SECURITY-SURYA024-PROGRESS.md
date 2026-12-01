# Surya 0.24.0 migration — IN PROGRESS, not release accepted

Worktree: `/home/user/mice-pr50-ubuntu`, branch for PR 50, starting HEAD
`4b17b2580ac7af8df0d81ec4c3991b5f89ac1142` (local and remote verified).
No deployment or accepted image was changed. Do not merge or publish this as a
completed replacement before the gates below pass.

## Verified

- Latest official stable Surya on GitHub and PyPI: 0.24.0.
- Official client now uses SuryaInferenceManager / RecognitionPredictor and
  Surya 2.5. No torch/transformers runtime dependency is necessary on CPU.
- Dependency stage built successfully on the pinned accepted Ubuntu 26.04 base;
  `uv pip check` passes. Dependencies are resolved to stable releases and hashed.
- Three adapter contract tests pass in a network-none, read-only container.
- Existing seccomp policy still denies socket creation with EPERM.
- Upstream llama.cpp backend includes a llama-cli stdio fallback for this policy.
  No library patches or relaxation of the network-denial policy were applied.
- llama.cpp stable v1.1.0 explicitly links b12774 assets; the stable annotated tag
  and asset tag resolve to identical commit 171527522610996f5f0acf12334e185156ca8f44.
  Downloaded archive SHA256 matches GitHub's published digest. Version command
  succeeds in the old Ubuntu Surya image; final runtime installs libgomp1.
- All six existing PNG fixture hashes match their existing reference manifest.

## Local downloads / background jobs

Artifacts: `/home/user/mice-local-artifacts/surya024` (outside Git/BuildKit).
Full official GGUF: 1,180,178,976 bytes; projector: 207,345,920 bytes.
Pinned Hugging Face revision and hashes are in `surya/models.lock.json`.
Download writes `.part` files and then SHA256SUMS. Check download progress and
exit evidence rather than assuming success.

Background build waits for model SHA256SUMS, then runs the new Dockerfile with
`surya_backend` and `surya_models` local contexts. A second background job waits
for successful build and invokes `scripts/validate-surya024.sh`.
Logs and `.exit` files: `/home/user/mice-pr50-results/surya024-*`.

## Preliminary scan ONLY

The dependency-stage image has 0 Critical / 0 High / 49 Medium / 5 Low under the
existing frozen Trivy DB. This is NOT a scan of the final image (which adds
llama.cpp and system libraries). Previous Ubuntu Surya has 4 Critical / 39 High /
69 Medium / 7 Low. No final security acceptance is claimed.

## Remaining release gates

1. Finish weights, verify pinned hashes, inspect final build exit/log.
2. Run real OCR under unchanged seccomp and offline container isolation: six
   existing PNG/reference pairs plus generated Russian fixtures. Inspect CER,
   WER, identifiers and full outputs; generated pages are not real scanned
   Russian documents. Locate and additionally test existing Russian documents.
3. Run baseline OCR with the same inputs and compare quality. Current quality
   script evaluates references, not baseline inference.
4. Final-image Trivy and baseline with identical DB, no suppression.
5. Complete CPU integration tests through parser_service / sandbox.local_call;
   lightweight dependency stage alone does not establish full extraction closure.
6. Implement and validate recommended stable vLLM GPU path without Docker socket
   exposure or weakened helper isolation. No NVIDIA device was found on this
   host; do not claim hardware GPU validation.
7. After acceptance only, update Compose, GPU override, offline export and old
   Ubuntu alternative/validation entrypoints; remove 0.14.7 from distribution.
   They intentionally still reference the rollback baseline at this stage.
8. Review, commit and push to PR 50; no changes have been pushed for this migration.
   Do not merge main. Preserve old local images/artifacts for comparison, not as
   members of the final distribution.

Model licensing needs review for the deployment: upstream code Apache 2.0;
weights have upstream's modified OpenRAIL-M commercial conditions.