# DLP results overview — implementation handoff

The branch implements a Django template/CSS prototype wired into the message detail tab on main. No detector, risk, policy, database or inference behavior is changed.

## Integrating the deployed risk/decision feature
The screenshot's "Оценка риска и решения политик" block is absent from base main. Do not remove that local feature or invent negative decisions. Reconcile its source into main first (or rebase this branch on the integrated revision). Pass its persisted decision rows as dlp_policy_decisions, adapting the presentation context to the following shape: name, status (matched/not_matched/disabled/not_checked/error/unknown/historical), status_label, reason, risk_filter_label. Pass only rows allowed by existing permissions; do not expose evidence snippets in reasons to users without original access. Filter out already rendered matched decisions or consolidate them into the active policy cards. The prototype renders stored policy hits from incidents when the decision data is unavailable, explicitly saying other decisions are unavailable. A missing hit is not a negative result.

Extend the category header with the stored category/applied risk and inheritance information from the deployed implementation, not a recalculation. Use a single category card with expandable rule details, retaining historical revisions, fragments and AND/OR/priority logic. In the collapsed additional checks section distinguish explicit negatives, unavailable, skipped, errors, and historical values; group by category if available. Do not infer a category negative from an individual negative ML score. Show separate historical versus current risk and preserve incident workflow decisions. Where current decisions exist, use their actual basis rather than inferring it from a historical hit.

## Color semantics
Use existing --high/--medium/--low and backgrounds for risk levels (low is blue in the current UI). Existing detector-enabled green for successful rule/policy execution; green never means a dangerous message is safe. Accent for informational/score graphics, muted for disabled/non-match/history, existing warning/error badges for incomplete and errors. Always include a text status; no new hex palette. Preserve dark mode and permissions.

## Minimal acceptance
Render the problematic message, one negative message and one historical/partial result. Verify saved findings, scores, thresholds, policy decisions, risk, links and permissions are unchanged; check narrow and dark layouts and keyboard disclosure. Run focused existing evidence/message presentation tests and the added helper tests. No broad performance tests or database migration needed. The prototype is not a verified production deployment.
