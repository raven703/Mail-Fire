# Saved analysis diagnostics

The details dialog starts with reasons for incomplete checks and manual decisions. Rule errors and skips carry stable reason codes; historical missing data remains unknown. Group coverage is displayed separately from the result of an individual rule. Native context checks record only metadata (rule/document/status/match count), no additional document bodies. A rule outside the execution route is not a negative result.

The existing worker status, policy decisions and risk retention remain conservative: PARTIAL is not reinterpreted as a clean analysis. Manual review and technical incompleteness are distinguished in the detailed presentation. The stored PARTIAL state is deliberately retained. Only when saved core status and trace prove that checks ran and no other technical error exists, the visible label becomes manual review. Historical records are never inferred to be review-only. No model or policy is changed. Old analyses are not rewritten.

Local acceptance: inspect the affected private message by ID; distinguish missing TF-IDF category, missing artifact and engine errors, verify context stage and actual routing. Do not copy real mail into Git. Check parser/runtime compatibility during rollout.
