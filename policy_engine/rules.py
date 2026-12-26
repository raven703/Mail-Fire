"""Pure policy evaluation with unique evidence counting and legacy aliases."""


def policy_matches(findings, conditions):
    """Unique source occurrences count; any/all applies to category coverage.

    min_risk is a per-finding threshold, min_count uses a conservative object count,
    and 'all' additionally needs one qualifying finding from every category.
    Existing policies default to 'any' for backward compatibility.
    """
    from app.evidence import ALIASES, object_count, unique_findings

    requested = {ALIASES.get(c, c) for c in conditions.get("categories") or []}
    result = [
        f
        for f in unique_findings(findings)
        if (not conditions.get('risk_filter_enabled', True) or f["risk"] >= conditions.get("min_risk", 0))
        and (not requested or f["category"] in requested)
    ]
    if object_count(result) < conditions.get("min_count", 1):
        return []
    if conditions.get("category_match", "any") == "all":
        if not requested or not requested.issubset({f["category"] for f in result}):
            return []
    return result


# Public API used by existing policy evaluation.
from app.rule_scope import classify_direction
