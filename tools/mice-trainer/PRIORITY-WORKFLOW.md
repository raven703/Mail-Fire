# Priority detection: research, integration and assembly

Research PC: Trainer, corpora, training, rules, experiments and calibration stay here.
Cancel full-workspace export; preserve all original research files and weights.
Assembly PC: receive approved runtime source via Git, all final trained models,
matching detection settings, required inference checkpoints and dependency versions.
Trainer, research corpora and experimental caches are not runtime dependencies.

## Stage 1 — research (current task, PR #29)

Use feature/mice-trainer and existing PR #42 RU4/Horizon candidates at
1d1d9ee9f8b6b00e8ae0b178fd15af0cefb19e86. No merge or working MICE changes.
Run tests/test_priority_detection.py in Trainer environment (previous local
report: 12 passed). Use B6000 trained artifacts and existing cached scores.
Read actual cache schemas; join by ID to original texts and labels; preserve
exact feature definitions, model hashes and inference settings. Adapt example
spec to available features. Include Financial SetFit/RuBERT/TF-IDF whole
document and Pricing RuBERT paragraph and 128-token views, SetFit, TF-IDF,
available RU4/Horizon evidence. Regenerate only missing scores with unchanged
models if necessary. No retraining, equal voting or stacking.
Calibrate on B-500-New only. One leading feature and one different-family
supporter: high threshold accepts independently; intermediate requires
support; low rejects. Compare with standalone classifiers. Report high-branch
precision/support separately. Raw scores are not probabilities.
Freeze all configurations before new holdout inference. B1000-A-100 is
diagnostic only; use independently authored B1000-B if available and unseen,
otherwise report missing fresh holdout. Do not tune on holdout. Report
precision, recall, F1, TP/TN/FP/FN, joint detection, exact label-set accuracy
and error analysis. Target 95% P/R/F1, not a forced pass. Prefer standalone
if priority detection does not generalize better. Quality only.
Save inputs/provenance, locked configurations, predictions and reports in
~/mice-trainer-data/research/priority-two-threshold/ without overwriting
earlier results. Stop for review before stage 2.

## Stage 2 — native integration after research decision

Implement approved detection logic in existing categories, detectors and
policies, no parallel engine. Preserve exact selected feature definitions,
tokenization/aggregation, thresholds, model identities and rule/hypothesis
settings. Add administrator settings and decision evidence; keep legacy
behavior for other categories. Distinguish failed inference from negative
evidence. Secondary evidence must not veto an available high-score leader.
Preserve manual model activation/rollback and version compatibility. The
research detection-config.json is not yet a native import package.
Verify native end-to-end decisions against frozen research results.
Reconcile existing PRs #29 and #42 with current main deliberately; do not
blindly merge conflicting historical branches.

## Stage 3 — assembly on second PC

Transfer ALL five final trained B6000 models (one multilabel TF-IDF, two
SetFit, two RuBERT) and any subsequently approved replacement/additional
trained models, not only the winning detector per category. Use the existing
models.zip format; retain metadata, hashes and compatible dependency versions.
Transfer runtime-required pretrained weights/tokenizers (including Horizon
when enabled), final native rules/categories, detector roles, both thresholds,
fragmentation, hypotheses, settings and version-linked quality report.
Do not transfer training-only checkpoints/corpora or the full workspace.
Publish runtime artifacts separately from Git history or transfer directly;
use compatible trusted files, verify checksums. No public release of secrets.
Build native MICE on the second test stand. Import all models using existing
administrator web import, verify category mapping and native CPU inference,
activate approved models manually; retain others as inactive candidates.
Apply matching native configurations, verify effective settings after restart,
run integration/acceptance tests, then assemble offline installation package
with runtime-required model assets and dependencies. Verify install and report
actual results. No claim of completion until those steps have run.
