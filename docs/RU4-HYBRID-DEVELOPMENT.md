# RU4 hybrid development — B-500-New

Status: untested candidate; development only. No production import, deployment or merge is authorized by this document.

## Scope

Keep existing RU4 identifiers and all other categories/policies unchanged. Extend only pack-ru2-financial-plans and pack-ru2-pricing in config/rulepacks/ru4_candidate.json. Original reference commit: 284173087cdb8408da6b11e672d2888af377a57c. No RU5. The base branch is the existing RU4 candidate (PR #27), not main; it predates the Horizon/Trainer implementations. Run the new rulepack as a data file using the current local evaluation environment and native matcher. Do not switch or merge the working deployment.

B-500-New is now a development/calibration corpus, NOT an independent test set. Preserve its SHA-256 and labels. Do not encode case IDs, company names, amounts, distinctive whole sentences or corpus-specific exceptions into rules. A new locked independent corpus is required after configuration selection. Prioritize detection quality only.

## Baselines (B-500-New, per category)

| Detector | Finance P/R/F1 | Pricing P/R/F1 |
|---|---|---|
| TF-IDF | .9317/1/.9646 | .9747/.5133/.6725 |
| SetFit | .9313/.9933/.9613 | 1/.6267/.7705 |
| RuBERT | .9167/.9533/.9346 | .9785/.6067/.7490 |
| RU4 original | .8000/.0533/.1000 | .6000/.0200/.0387 |
| Horizon original | .7976/.8933/.8428 | .7626/.7067/.7336 |

## Iteration 1

1. Preserve all original predictions and baseline files. Verify dataset and model hashes and match all predictions by ID, never row position.
2. Run native rulepack validation and the native matcher on the new RU4 file using the same subject/body construction and normalization setting as the baseline. Compare original and expanded RU4, then additionally compare with the production-equivalent detect/high normalizer (clearly separate runs). Store rule-level matched terms, spans, title, raw evidence and decisions for all 500 emails. No fabricated probabilities for keyword rules. Test finance and pricing against opposite-category-only negatives, hard negatives, ordinary negatives and dual-label examples. Check that the other ten categories and policy objects are unchanged.
3. Independently evaluate each alternative in config/experiments/ru4_horizon_candidates.json using the current local Horizon implementation and pinned weights. These are native per-rule configurations nested inside an experiment catalog, not a rulepack or installable defaults file. Call validate() on each inner object, preserve old defaults, compare on identical input and save per-hypothesis/window scores if available. The included thresholds are starting points only.
4. Reuse saved continuous scores for TF-IDF/SetFit/RuBERT and original Horizon. If scores or evidence are absent, disclose and obtain them through native inference, without retraining. Scan thresholds on B-500-New as development only. Do not treat raw scores across models as calibrated comparable probabilities. Keep original results as baseline.
5. For each category, test individual methods, all subsets, ANY/ALL and k-of-n decisions using one vote per detector family (do not count multiple matches from a dictionary as independent votes). Include asymmetric candidates: high-confidence ML evidence OR corroborated lower-confidence evidence; strong rule evidence OR ML; weaker rule evidence AND ML. Use explicit Boolean conditions or separate thresholds, not uncalibrated probability averages. Evaluate the original and expanded RU4 incremental contribution with the same ML configuration. Report which rules add unique TP and which add FP, and remove/tighten general sources of FP. Verify what existing category/policy mechanism can actually represent; unsupported expressions are offline research only, not claims about production functionality. Do not introduce a parallel classification engine.
6. Semantic Reference: only evaluate if appropriate, independently sourced category exemplars and existing native infrastructure are available. Never use a B-500-New evaluated email itself as a reference. Report availability and reference provenance; otherwise mark not evaluated.
7. For each candidate, store TP/TN/FP/FN, P/R/F1, FP by negative subtype, both-label exact detection and per-email predictions. Report best F1, best recall at precision >= .95, and Pareto frontier. Target .95+ precision/recall/F1 as aspiration, not a pass guarantee. No runtime or resource ranking. Inspect every remaining FP/FN semantically and suggest general changes. Do not silently relabel ambiguous samples; record potential annotation disagreements separately.
8. Save findings locally outside Git, including exact config hashes, threshold choices and matched evidence. Iterate only on documented generalizable changes, preserve prior best. Report results as development results; final independent validation must use a new unseen corpus with frozen rules/hypotheses/thresholds/combination. No training, no production changes and no dataset/model uploads.

## Caveats

Broad new lexical rules deliberately expose potential weak evidence; their matches are not necessarily sufficient alone to establish protected information. Native flexible rules use one required anchor and weighted optional terms in a bounded window, not semantic OR groups. Local exclusion phrases suppress a nearby occurrence only. Do not assume all new rules should be enabled in the final configuration. The first iteration has not been run on the native matcher here; native validation and actual metrics are required. The source corpus is synthetic, with only 15 long/very long samples; do not infer real-mail performance or long-document robustness.
