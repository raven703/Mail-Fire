# Follow-up: extract_native ZIP fails when nested Gitleaks exceeds RLIMIT_AS

Discovered during parser validation in PR #50; present in both original and
Ubuntu parser. This task is separate from the OCR image migration.

## Reproduce

Run the existing `parser/test_functional.py` in an isolated parser container.
POST `/parse` with `operation=extract_native`, name `sample.zip`, and a base64 ZIP
containing one harmless text file. It returns `status=FAILED`,
`details.error=RuntimeError`. Normal `extract` ZIP and direct `scan` succeed.

## Cause / constraints

Native extraction uses the default 3 GiB RLIMIT_AS. Archive extraction invokes
static scanning, including Gitleaks, whose WASM runtime reserves more virtual
address space. The regular extraction/scan path already uses a distinct limit.
Do not disable scanning, bypass seccomp, increase global limits or weaken
container isolation merely to make the test pass.

## Acceptance criteria

- Harmless ZIP native extraction returns expected text through the existing API.
- Resource ownership and helper lifetime remain bounded; malicious archives,
  traversal, expansion bombs and secret-bearing content remain checked.
- Add regression tests for original reproduction and timeout/resource rejection.
- Preserve nonroot, read-only root, no capabilities, no-new-privileges and denied
  sandbox networking. No fix is included in this migration.