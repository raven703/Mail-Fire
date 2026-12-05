# Category risk implementation

## Contract

- `Category.base_risk`: integer 0..100; new categories default to 70.
- `CategoryRule.inherit_risk`: new rules default to inheritance; explicit rule risk, including zero, is retained independently.
- Migration `records.0011_category_risk` marks every pre-existing rule as individual, derives category defaults from the maximum live rule risk (70 if none), and does not change policy conditions or evidence.
- `Category.override_builtin_risk` defaults off. Explicit activation changes only risk on existing nonzero native findings, not detector validation or context annotations.
- `conditions.risk_filter_enabled`: false bypasses only the per-finding risk threshold. Absence preserves legacy `min_risk` semantics. New UI/API policies without an explicit minimum default to no risk filter.
- Low 0–39, medium 40–69, high 70–100. Confidence and risk are independent.

## History and reevaluation

Each new evaluation request freezes policy revisions and risk/detector settings in its work-item payload. The worker applies risk only to saved confirmed findings. Source `AnalysisRevision` and confidence remain unchanged. `Evaluation.risk_findings` stores applied/original risk, and `decisions` stores a reason per policy. Supporting rules participate independently; disabled/deleted rules cannot inflate the maximum. Unknown legacy provenance retains stored risk explicitly.

Changes in rule detector configuration, active rules, or category combination generate a full-reanalysis advisory. Policy-only evaluation never attempts to recreate detections with new models/thresholds. Previous evaluation snapshots are preserved, notifications are created only with a new incident, and analyst decisions are not reset. No-current-match evaluations mark previous policy hits inactive but retain incident evidence/risk as history.

## Explicit installation setup

`python manage.py configure_category_risk` previews the agreed setup profile. `--apply` converts live non-context rules to inheritance and disables additional risk filtering in nonarchived policies, preserving their other conditions. Only the exact redundant `MICE smoke: confidential` policy is archived. All mutations are audited; this is deliberately not an automatic migration. Category names/IDs and model settings remain unchanged.

Suggested/implemented profile: explosion/violence 95; sabotage 90; extortion/phishing/exfiltration/credentials 85; commercial/code/reference 80; finances 75; pricing/prompt injection 70; personal data 60; phone 30; email 20; malware/private keys 95. Native context annotations retain zero risk.

## Transfer and deployment

Native detection settings export includes risk metadata and policy mode; old v1/v2 packages without the metadata retain individual rule semantics. Rulepacks support risk metadata; production database fixtures carry model fields and old rule fixtures explicitly restore individual mode. No message/incident/model transfer was added.

Back up the database and deployment configuration, apply migrations, run the explicit setup profile, and update application images offline. Local compose changes are deployment-only and must not enter the commit. Browser acceptance is performed by the administrator. Existing historical messages are not automatically reevaluated in bulk: reevaluation can create new incidents/notifications and should be requested explicitly.

Rollback: restore the protected predeployment database dump and deployment image configuration together. Reversing the additive migrations alone discards the new diagnostics/risk settings and is not a full rollback of audited setup changes.