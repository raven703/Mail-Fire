# RU4 hybrid development — iteration 2

Status: candidate only, not evaluated. This supersedes iteration 1's working instructions while preserving its historical evidence. No production changes or merge.

## Frozen baseline

Iteration 1 revision: 27733196c0451d49405b93cd6a5d6299f4a649c6.
B-500-New dataset SHA-256: 7fe1b9dbbe7f782ff0fe3699015642a2636acffebbd9b42b036cf77ce10809db.

Use the original saved outputs in /home/user/mice-trainer-data/research/RU4-hybrid-iteration1/ and /home/user/mice-trainer-data/evaluation/B500-New/. Keep immutable copies of the previous rulepack and its selected rule identities.

Finance (freeze unchanged):
TF-IDF >= 0.6231855874738178 OR (TF-IDF >= 0.3165830966618573 AND Horizon.concrete_internal_plan >= 0.21480503678321838).
Expected TP=150 FP=3 FN=0 TN=347, F1=0.9900990099009901.

Pricing (reproduce as baseline, not a production recommendation):
2 of 5 families:
- TF-IDF >= 0.3547340784341022
- SetFit >= 0.003139127278700471
- RuBERT >= 0.0022635823115706444
- Horizon.specific_vs_generic >= 0.1
- RU4 selected-zero-FP-rules from iteration 1
Expected TP=135 FP=4 FN=15 TN=346, F1=0.9342560553633218.
Recall at P>=95% variant: same except Horizon threshold 0.06288439407944679; TP=137 FP=7 FN=13 TN=343.
Never treat these extremely low model scores as calibrated probabilities or as independent high-confidence evidence.

## Source-based changes

The uploaded error records show 15 pricing FN at best F1, 10 of those with both labels. All 15 have SetFit scores between 0.00238975 and 0.00269722. This motivates testing localized text analysis; it does not prove a specific cause. Four pricing FP include technical terminology, ordinary billing correction and property/parts returns. Do not blanket-exclude documents containing those words: genuine disclosures may coexist.

The pricing rulepack is now exactly 30 rules, within the native limit; finance remains 26, other categories and policies unchanged. Rule order changed in pricing, so old index-based IDs cannot be reused as new rule IDs. In zero-based iteration-1 order, the first 18 new pricing rules retain old indexes [1,6,10,12,19,22,23,25,28,30,35,36,37,38,39,41,42,44]; the next five retain [13,15,18,31,34]; the last seven are new. Map by exact title AND canonical config hash. The five retained mixed rules contributed additional TP over the old best hybrid when OR-ed individually but also FP. New rules are deliberately broad candidates, not proven matches. Do not assume all 30 should act as one positive vote. Removed rules remain in Git at iteration-1 revision; do not conclude that zero hits in this corpus means globally useless.

## Required experimental runs

1. Reproduce the two frozen baseline expressions against all 500 saved rows (ID join, identical category and score comparison). Abort comparison if baseline cannot be reproduced. Run native rulepack parse() on the revised complete pack. Verify all 12 categories, unchanged other 10 categories, unchanged finance/policies, native rule metadata, rule count and full JSON byte limit. Run native matcher on every email and report exact per-rule TP/FP and unique contribution. Compare original RU4, iteration-1 selected 18, all 30, selected 18 + new seven, selected 18 + individually useful mixed/new rules. Preserve titles and canonical config hashes. Compare false negatives rescued and additional false positives against the same hybrid baseline. No rule votes counted more than once.
2. Keep the existing Horizon variants and add the two new pricing candidates local_trade_economics and deal_disclosure_vs_operations. Validate each via the current app.horizon.validate. Evaluate using same weights, same whole-document/window settings, then compare localized fragments separately. Preserve per-window/hypothesis raw scores and exact source spans.
3. Investigate pricing models on localized fragments, independently of labels. Compare complete text (exact original construction), paragraph/sentence groups (e.g. 1–3 consecutive sentences with overlap, not isolated single words) and token-aware overlapping windows (e.g. 128/256/384 tokens with 50% overlap, actual tokenizer limit enforced for neural models). Use deterministic segmentation over the entire 500-email corpus, not only errors. Preserve theme treatment; compare subject+body baseline to fragment-only and subject+fragment variants separately. Never silently truncate; document actual coverage, max fragment size and offsets. For TF-IDF use the same trained vectorizer; for SetFit/RuBERT use unchanged models with native scoring. Aggregate each family per email (max or top2 mean, separately) and retain the whole-email score as a separate feature, not an extra family vote. Do not train or change weights. Horizon already has native 800-character stride / 900-character windows; compare those with sentence-group evidence without claiming production support for alternative segmentation.
4. Compare hybrid conditions for pricing: original vote 2 of 5, strong ML standalone OR corroboration, weak dictionary AND semantic confirmation, corroboration on overlapping source spans (only where genuine spans are available), and alternative thresholds per family/view. Distinguish strong RU4 matches from weak RU4 evidence offline. Test stricter handling of the SetFit/RuBERT near-floor vote, including excluding the pair as sole confirmation unless corroborated by another family. Do not blanket veto pricing when finance matches. Report if fragment matching increases FP from public tariffs, unrelated technical use or routine fulfillment. For exclusion hypotheses, verify that a true disclosure in a mixed letter is not suppressed by an unrelated administrative sentence. Never hard-code IDs, exact amounts, names or one-off phrases from the development set.
5. Quality only: maximize F1 and report max recall with P>=95%, full Pareto frontier, and whether both P and R reach 95%. Baseline must remain available if new candidates regress. Track both-label exact detection (baseline 40/50) and full label-set accuracy (baseline 95.8%). Use same labels, report disagreements without modifying corpus. Include ablation of each family and improvement over iteration 1 for every selected result, not just individual detector F1. Do not evaluate Semantic Reference without independent category exemplars.
6. Save REPORT.md, summary.json, selected-configurations.json, rule-attribution.json, remaining-errors.jsonl, full predictions, fragment-score details, input/config hashes and final-verification.json under /home/user/mice-trainer-data/research/RU4-hybrid-iteration2/. Preserve iteration 1. List any unsupported native policy expressions and do not implement a parallel production engine. All changes remain research only; independent test with a frozen configuration comes later. No merge, no model import, no changes to working MICE, no corpus/weights in Git.

The expanded rulepack has been structurally checked against limits, not executed through native parse or matcher by the PR author. No metrics for iteration 2 have yet been established. A useful outcome may be no gain; report honestly rather than forcing perfect development scores.
