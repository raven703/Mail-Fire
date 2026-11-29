# RC2: automatic configured MICE deployment

This is the implementation specification for the first (development) PC.
RC1 remains an immutable previous candidate; it is NOT the desired final
handoff. Implement and publish RC2 in the existing PR #29, feature/mice-trainer,
without a new branch or PR. Preserve PR #42 history and existing features.
The second PC must need only the updated GitHub release, compatible local
Horizon (if used), and the usual deployment credentials. No manual UI setup
or repeat research/quality benchmarks on the assembly PC.

## A. Managed RU4 replacement

Use all 12 categories and 8 policies in config/rulepacks/ru4_candidate.json,
not only the two B6000 categories. Preserve canonical IDs and INN/PHONE aliases.
Extend the native settings transfer and managed pack upgrade; reuse the native
transaction/audit/policy revision mechanisms. Inspect policy_engine/ru3.py and
the calibrated historical identity variants, and existing install/seed paths.
Identify RU3-owned rules by deterministic legacy/calibrated IDs and reliable
ownership records, not category prefix/title alone. Soft-delete/disable those
rules when applying RU4; preserve historical findings, snapshots and independent
user-created rules, including those in shared categories. Preserve unrelated
categories, policies, and settings. Do not delete all rules of a category.
Support fresh installs and managed RU3 upgrades. Use stable RU4 rule IDs,
a new managed-pack marker and versioned provenance; repeated application
must not duplicate rules or policies, re-run inference, or re-enable archived
rules. Prevent old RU3 bootstrap/update commands from reintroducing RU3
after RU4 installation. Save pre-change config/DB backup through normal
deployment mechanisms. Apply changes atomically, report counts and conflicts.

## B. Native settings package with policies

Extend records/detection_settings.py and UI/CLI export/import to include all
native policy fields (stable identity or unambiguous managed name, enabled,
shadow, archived where applicable, priority, all supported conditions,
category references). Use versioned schema and backward-compatible v1 import.
Validate conditions through existing native validation, canonical category IDs
and references, prohibit accidental replacement of unrelated policies, keep
policy revisions/history. For RU4-managed policies use the eight template
policies; preserve existing intentional local policy conditions where not
explicitly replaced by the agreed managed policy configuration and document
precedence. On fresh install activate the managed policies for the ready
categories; in particular Commercial secrecy must be enabled and non-shadow
with appropriate category references and effective risk/min_count conditions.
Do not globally activate unrelated user policies. Export/import must not carry
secret integration credentials or original reference documents.
A category-only staging pass must not enable anything before model import.

## C. Preconfigured detection (no tuning)

Include all five unchanged B6000 artifacts. Use SHA-256 identity and original
native model format. Import all five (one TF-IDF, two SetFit, two RuBERT);
keep available as selectable models. Explicit model binding works without
global publication; enable only intended rule/category/gates, avoid global
activation that changes other categories. Use exact saved thresholds/settings:

* Financial plans pack-ru2-financial-plans: SetFit, paragraphs without subject,
  max, the frozen v3 selected configuration (native 2048 limit), using
  /home/user/mice-trainer-data/research/multiscale-context/run-20261129-context-v3/
  detection-config.json and original score metadata.
* Commercial conditions pack-ru2-pricing: RuBERT 128-token windows with
  subject, top2_mean, the earlier saved B1000 diagnostic feature
  RuBERT.tokens128.subject+fragment.top2_mean (P 90.91%, R 100%, F1 95.24%).
  Recover EXACT threshold from the earlier B500-locked score/config and
  verify its provenance and exact overlap/token budget/tokenization. It is
  NOT the later 128/no-subject/max variant or v3 paragraph winner.
  If not recoverable, report missing exact value rather than invent one.
  Check earlier vs native fragment semantics; if different implement the
  needed exact compatible option or explicitly report mismatch.

User selected these candidates from prior diagnostic results; independent
quality is not established, do not claim 95% guaranteed. No re-fitting.
Both categories active, OR with only the designated managed ML rule enabled
for each (standalone behavior); retain RU4 dictionaries, other models,
Horizon hypotheses and priority/AND/OR options as configurable alternatives
without enabling them for these two categories. Preserve independent user
rules; report any existing enabled ones that would alter standalone behavior
and handle in a documented non-destructive manner. Other 10 RU4 categories
use their provided native rules and active configuration; no invented tuning.
Ensure risk of selected ML evidence meets applicable commercial policy
min_risk (RC1 uses rule risk 50 vs policy 60; set compatible risk explicitly),
min_count and category references so actual detections create incidents.
Horizon checkpoint must not be uploaded. It is optional for selected defaults.
Do not enable external LLM, training or unused neural/Horizon gates.
Enable the native ML inference gate and required profile for selected rules.
Retain existing normalizer settings unless required by frozen feature semantics;
record effective preprocessing explicitly.

## D. One automated assembly path

Provide an executable, non-interactive handoff command/script for second PC,
using standard Docker Compose and native CLI, not an external classifier:
download RC2, checksum verify, exact source revision, backup existing DB/settings,
build and start services, migrate, stage missing categories inactive, import
all models idempotently by checksum (avoid duplicate CLI imports on retry),
apply complete RU4/policies/config atomically, enable required flags,
restart services, verify installed configuration and healthy services.
Do not force reinstall Horizon. If local compatible Horizon absent, selected
defaults must still work; report optional component unavailable.
Use existing env secrets, do not publish them. No manual web clicks required.
No repeat corpus experiments, threshold search, full benchmarking or retraining.
Basic automated functional checks of changed import/upgrade logic on first PC
are required; second PC only normal assembly/startup/import verification,
not a new research campaign. Include simple real message-to-incident smoke
for both configured categories if available, without requiring user action.
Stop and report failures, do not mark success on a partial application.

## E. Publish RC2

Update source, tests, prepare_detection_handoff.py, HANDOFF.md and manifest
to agree on the new native schema, all 12 categories, eight managed policies,
active selected configurations and automation. Keep all five weights byte-
identical. Publish new immutable release mice-detection-20261129-rc2 with exact
source SHA, models.zip (reuse artifact contents), new settings package with
policies, model manifest, SHA256SUMS, HANDOFF and assembly script if separate.
No full workstation export, no Horizon, no corpora, no base models or venv.
Verify GitHub uploaded asset metadata; report actual SHA and URL, automatic
command, and precise activation settings. Do not merge main yet. The local
agent must obtain saved Pricing threshold and publish binary assets because
they are not available in the Git source tree.
