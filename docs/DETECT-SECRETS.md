# Offline secret scanning — PR #50

Validated 2026-11-30, starting at 9b8192b. Official stable Yelp detect-secrets
1.5.0 is pinned in pyproject.toml, uv.lock and both parser locks. Official PyPI
release metadata is saved in parser/detect-secrets-results/upstream-release.json.
No preliminary comparative research or long benchmarks were performed.

## Integration and compatibility

app/secret_scan.py calls SecretsCollection.scan_file through the Python API,
using only built-in plugins, a fixed .txt filename in a temporary sandbox
directory, and ephemeral default settings. Credential verification is explicitly
disabled. No user baseline/config is loaded. Allowlist comments in submitted
mail cannot suppress scanning. UTF-8 invalid bytes are replaced before scanning.
Plugin heuristics remain upstream defaults; coverage is not claimed identical
to the previous engine and validity of a credential is never checked.

The SECRET category, secret rule_id, risk 90 and finding schema are preserved.
Engine/source identity is now detect-secrets and detector_rule contains the
upstream secret type. Policies and category configuration are unchanged.
Existing analysis helper IPC is retained with the backend-neutral secrets
operation; it is still an isolated process, not a microservice. Deadlines,
process-group cleanup, Landlock/seccomp, memory/PID/resource protections and
network denial remain intact. No additional privileges or network access.

The old executable installation script and Docker COPY/install steps are removed.
New final images contain no old scanner executable or its Go module dependency
inventory. Local original/before-replacement images and historical raw reports
are intentionally preserved as evidence, not used as deployed services. Historical
Ubuntu comparison documents are clearly marked superseded; raw audit data has
not been rewritten to conceal old findings.

## Validation

- 30 tests passed in the rebuilt parser image: scanner/YARA, schema, clean and
  binary inputs, password/API key/GitHub token/private key fixtures, no network
  or verification attempts, untrusted allowlist, unified analysis, real sandbox
  helpers, deadlines, fork/IPC and PID-exhaustion recovery.
- 19 HTTP/parser regression checks passed on each rebuilt image, including
  native ZIP extraction (the earlier issue #51 symptom no longer reproduces).
- All 6 RapidOCR/PaddleOCR cases passed offline in the rebuilt OCR image.
- uv pip check: 94 parser and 122 OCR distributions, all compatible.
- OCR model hashes and recognition results retained in the test logs; no model
  or heavy dependency redownloads. Models/venv reused from local seeds.
- A preliminary host test run failed 3 environment-sensitive isolation cases;
  rerunning the full targeted set inside the correctly constrained image passed
  all 30. Both logs are retained, not treated as application regressions.

## Trivy

Both rebuilt Ubuntu images scanned on one frozen DB; before/after SHA256 matches.
Default vulnerability/secret scanning, no ignore rules or vulnerability filters.

| Current candidate | CRITICAL | HIGH | MEDIUM | LOW | Total | Docker size |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| parser | 0 | 0 | 49 | 5 | 54 | 1.08 GB |
| OCR-parser | 0 | 0 | 50 | 5 | 55 | 3.50 GB |

Pre-replacement Ubuntu sizes were 1.11 GB / 3.53 GB. All remaining findings have
no FixedVersion in the frozen DB and are recorded in each detect-secrets-results folder;
no custom packages, patches or suppression. Trivy advisory coverage is not proof
of absence of vulnerabilities. OCR retains the public sample-URL secret finding
in a third-party scikit-image docstring. AppScreener was not available.

Build only the alternatives, without production Compose:

```sh
docker build -f parser/Dockerfile.ubuntu -t mice-security-pr50-parser:ubuntu26.04 .
docker build -f ocr-parser/Dockerfile.ubuntu -t mice-security-pr50-ocr:ubuntu26.04 .
sh parser/validate-detect-secrets.sh
```

Results are in parser/detect-secrets-results and ocr-parser/detect-secrets-results.
Production containers/tags, Runtime/converter and other images are not rebuilt.
No merge to main.