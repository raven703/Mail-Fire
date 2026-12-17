"""Aggregate diagnostics for category trials; never detection evidence."""


def diagnostic(rule, document, reference=None, reference_id=None, reason=""):
    options = rule["config"]
    method = options.get("method", "combined")
    return {"rule_id": rule["id"], "title": rule.get("title") or rule["id"],
            "document": document, "method": method, "reference": reference,
            "reference_id": reference_id, "reason": reason,
            "threshold": options.get("min_similarity", .2 if method == "russian_docs" else .85),
            "min_inliers": options.get("min_inliers", 8),
            "min_inlier_ratio": options.get("min_inlier_ratio", .35),
            "pages": 0, "areas": 0, "best_score": None, "best_page": None,
            "below_threshold": 0, "other_class": 0, "unknown_class": 0,
            "cv_checked": 0, "cv_rejected": 0, "best_cv": None, "matches": 0}


def best(row, score, page, label=None):
    if row["best_score"] is None or score > row["best_score"]:
        row.update(best_score=score, best_page=page, best_label=label)


def observe_vector(row, score, page, cv=None):
    row["areas"] += 1
    best(row, score, page)
    if score < row["threshold"]:
        row["below_threshold"] += 1
        return False
    if row["method"] == "combined":
        row["cv_checked"] += 1
        accepted = (cv is not None and cv["confirmed"] and
                    cv.get("inliers", 0) >= row["min_inliers"] and
                    cv.get("inlier_ratio", 0) >= row["min_inlier_ratio"])
        previous = row["best_cv"]
        if previous is None or score > previous["score"]:
            row["best_cv"] = {"score": score, "page": page,
                              "inliers": (cv or {}).get("inliers", 0),
                              "ratio": (cv or {}).get("inlier_ratio"),
                              "confirmed": bool((cv or {}).get("confirmed")),
                              "accepted": bool(accepted)}
        if not accepted:
            row["cv_rejected"] += 1
            return False
    row["matches"] += 1
    return True


def observe_classifier(row, allowed, label, kind, score, page):
    row["areas"] += 1
    if kind is None:
        row["unknown_class"] += 1
    elif kind not in allowed:
        row["other_class"] += 1
        if row.get("other_score") is None or score > row["other_score"]:
            row.update(other_score=score, other_label=label, other_page=page)
    else:
        best(row, score, page, label)
        if score < row["threshold"]:
            row["below_threshold"] += 1
