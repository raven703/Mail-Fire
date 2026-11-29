# Context research — 2026-11-29

Final validated run (research data is intentionally outside Git):

`/home/user/mice-trainer-data/research/multiscale-context/run-20261129-context-v3/`

Four unchanged B6000 neural models, real CUDA FP32 inference on RTX 4060.
All 128/256/512/768/1024/1536/2048 contexts are architecturally supported:
position embeddings have 2048 rows, tokenizer model_max_length=2048, two specials.
Native input probes observe SetFit 2048 and RuBERT 512; explicit-ID scoring passes
native parity checks and word-embedding hooks verify every actual nonpadding ID.
All four development runs and selection precede frozen configuration and diagnostic
inference. No retraining, equal voting, runtime changes or diagnostic tuning.

226 configurations per model, including 36 cross-scale priority candidates.
904 model/configurations, evaluated on both corpora: 1808 independent metric
checks, 2400 model/mail prediction rows. Full metrics/strata/error IDs are in the
external REPORT.md, ALL-CONFIGURATIONS.md, summary.json and predictions-all.jsonl.

## Development-selected overall candidates

| Model | Category | Feature | B500 P/R/F1 (%) | Diagnostic P/R/F1 (%) | B500 FP/FN | Diagnostic FP/FN |
|---|---|---|---|---|---|---|
| SetFit model-2 | Financial | paragraph.body.max | 96.71/98.00/97.35 | 96.77/100/98.36 | 5/3 | 1/0 |
| SetFit model-3 | Pricing | paragraph.subject.max | 94.33/88.67/91.41 | 83.87/86.67/85.25 | 8/17 | 5/4 |
| RuBERT model-4 | Financial | paragraph.subject.max | 94.81/97.33/96.05 | 93.75/100/96.77 | 8/4 | 2/0 |
| RuBERT model-5 | Pricing | paragraph.body.top2_mean | 88.82/90.00/89.40 | 87.88/96.67/92.06 | 17/15 | 4/1 |

Best fixed-size contexts, excluding paragraph controls, selected on B500:
SetFit Financial/Pricing: 128.subject.windows.top2_mean;
RuBERT Financial: 512.body.windows.top2_mean;
RuBERT Pricing: 128.body.windows.max.
These are observed development winners, not proven globally optimal contexts.

Best multiscale B500 F1 is below the paragraph control for all four models:
96.75 / 89.97 / 95.15 / 85.81 respectively. Diagnostic changes are mixed;
no generalization advantage is established and no diagnostic winner is selected.
The three-metric 95% target is not attained for Pricing. Previous frozen
TF-IDF/Horizon Financial priority still has better B500 results (98.68/99.33/99.00),
but worse diagnostic results; do not choose a new configuration using diagnostics.

## Critical corpus limitation

B500 has only 5 body-token lengths >512 and zero >1024 (max 588).
Diagnostic A-100 has 10 >512 and zero >1024 (max 627).
No fresh independently authored unseen B1000-B found locally. Large contexts
are technically exercised with full-size probes, but their quality advantage
cannot be established without genuinely long independently authored mail.

551 protected input files were unchanged. Frozen config SHA256:
`6e86ab5a15cbd1a09fed3564e03cbf46c7666c1d630ec65f6d114291143a4ec9`.
The first failed attempt and the second run with incomplete SetFit hook audit
are retained separately; only v3 is the final validated result.

## Validation and reproduction

Run `trainer.py multiscale --device cuda --output NEW_ABSOLUTE_PATH`, then
`multiscale_verify.py --output SAME_ABSOLUTE_PATH` using Trainer Python.
See README.md for absolute command examples. Outputs are research artifacts,
not native MICE import configurations. Review before integration.

Core Trainer/priority/context/import-double tests passed. Wider infrastructure
tests: 94 passed, one failure and five setup errors because Django is not installed
in the isolated training environment. No server dependencies were installed and
no working MICE was modified to bypass that limitation.