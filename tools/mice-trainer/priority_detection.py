"""Offline two-threshold priority detection on cached detector scores.

No model training, inference, Django, or production configuration changes.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Expected finite numeric score/threshold")
    return value


def name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty name")
    return value


def family(feature):
    return name(feature).split(".", 1)[0].casefold()


def read_rows(path):
    raw = path.read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
    ids, groups, texts = set(), set(), set()
    for row in rows:
        ident = name(row["id"])
        group = name(row["group_id"])
        labels = row["labels"]
        if not isinstance(labels, list) or not all(isinstance(v, str) and v for v in labels):
            raise ValueError("Invalid labels")
        if len(set(labels)) != len(labels):
            raise ValueError("Duplicate label")
        text = row.get("text")
        if text is None:
            text = row["subject"] + "\n" + row["body"]
        normalized = digest(" ".join(name(text).casefold().split()))
        if ident in ids or normalized in texts:
            raise ValueError("Duplicate id or normalized text")
        ids.add(ident)
        groups.add(group)
        texts.add(normalized)
    if not rows:
        raise ValueError("Empty score corpus")
    return rows, {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "ids": sorted(map(digest, ids)),
        "groups": sorted(map(digest, groups)),
        "texts": sorted(texts),
    }


def score(row, field, feature):
    values = row.get(field)
    if not isinstance(values, dict) or feature not in values:
        raise ValueError(f"Missing score {field}/{feature} for {row['id']}")
    return number(values[feature])


def validate(config):
    if config.get("mode") not in ("standalone", "priority"):
        raise ValueError("Unsupported detection mode")
    name(config["score_field"])
    lead = config["leader"]
    name(lead["feature"])
    low, high = number(lead["lower"]), number(lead["upper"])
    if low > high:
        raise ValueError("lower > upper")
    support = config.get("supporter")
    if config["mode"] == "standalone":
        if low != high or support is not None:
            raise ValueError("Standalone must have one threshold, no supporter")
    else:
        if low >= high or support is None:
            raise ValueError("Priority requires lower < upper and a supporter")
        if family(lead["feature"]) == family(support["feature"]):
            raise ValueError("A detector family cannot corroborate itself")
        number(support["threshold"])
    return config


def decide(row, config):
    """High score stands alone. Medium requires a different detector family."""
    validate(config)
    field = config["score_field"]
    lead = config["leader"]
    value = score(row, field, lead["feature"])
    support = config.get("supporter")
    corroborates = False
    if support is not None:
        # Validate even when not needed: unavailable scores are not negatives.
        corroborates = score(row, field, support["feature"]) >= support["threshold"]
    if value >= lead["upper"]:
        return True, "standalone_high"
    if value >= lead["lower"] and corroborates:
        return True, "corroborated"
    return False, "unconfirmed_medium" if value >= lead["lower"] else "below_lower"


def metrics(pred, truth, n):
    tp = (pred & truth).bit_count()
    fp = (pred & ~truth).bit_count()
    fn = truth.bit_count() - tp
    tn = n - tp - fp - fn
    return dict(TP=tp, TN=tn, FP=fp, FN=fn,
                precision=tp / (tp + fp) if tp + fp else 0.0,
                recall=tp / (tp + fn) if tp + fn else 0.0,
                f1=2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0)


def truth_mask(rows, category):
    mask = sum(1 << i for i, row in enumerate(rows) if category in row["labels"])
    if not 0 < mask.bit_count() < len(rows):
        raise ValueError(f"Missing positive/negative coverage for {category}")
    return mask


def thresholds(values, explicit, grid):
    # Quantile grid uses scores only, never holdout labels or a 0.9 assumption.
    if explicit is not None:
        if not isinstance(explicit, list) or not explicit:
            raise ValueError("Thresholds must be a nonempty array")
        return sorted(set(map(number, explicit)))
    unique = sorted(set(values))
    return sorted({unique[round(i * (len(unique) - 1) / (grid - 1))]
                   for i in range(grid)})


def features(rows, field, specs, grid):
    result = []
    seen = set()
    for item in specs:
        feature = name(item["feature"])
        if feature in seen:
            raise ValueError("Duplicate candidate feature")
        seen.add(feature)
        values = [score(row, field, feature) for row in rows]
        masks = [(t, sum(1 << i for i, v in enumerate(values) if v >= t))
                 for t in thresholds(values, item.get("thresholds"), grid)]
        result.append((feature, masks))
    return result


def rank(m):
    return m["f1"], m["precision"], m["recall"]


def calibrate(rows, category, spec, grid=21, min_precision=.95, min_high=10):
    """Search one leading feature and at most one different-family supporter.

    High-confidence branch is gated by empirical precision and support.
    Return standalone comparator and best eligible priority candidate separately.
    """
    if type(grid) is not int or not 2 <= grid <= 101:
        raise ValueError("grid must be 2..101")
    if not 0 < number(min_precision) <= 1 or type(min_high) is not int or min_high < 1:
        raise ValueError("Invalid high-branch gate")
    n = len(rows)
    truth = truth_mask(rows, category)
    field = name(spec["score_field"])
    leaders = features(rows, field, spec["leaders"], grid)
    supporters = features(rows, field, spec.get("supporters", []), grid)
    if not leaders:
        raise ValueError("At least one leading candidate required")
    baseline = best = best_p95 = None
    tested = eligible = 0

    def candidate(feature, low, high, support, pred, solo):
        config = dict(mode="priority" if support else "standalone", score_field=field,
                      leader=dict(feature=feature, lower=low, upper=high), supporter=support)
        return dict(config=config, metrics=metrics(pred, truth, n),
                    high_branch=metrics(solo, truth, n),
                    rescued=metrics(pred & ~solo, truth, n))

    for feature, masks in leaders:
        for index, (high, solo) in enumerate(masks):
            single = candidate(feature, high, high, None, solo, solo)
            if baseline is None or rank(single["metrics"]) > rank(baseline["metrics"]):
                baseline = single
            sm = single["metrics"]
            if solo.bit_count() < min_high or sm["precision"] < min_precision:
                continue
            for low, medium_or_high in masks[:index]:
                medium = medium_or_high & ~solo
                for other, options in supporters:
                    if family(feature) == family(other):
                        continue
                    for cutoff, other_mask in options:
                        tested += 1
                        rescued = medium & other_mask
                        if not rescued:
                            continue
                        eligible += 1
                        current = candidate(feature, low, high, dict(feature=other, threshold=cutoff),
                                            solo | rescued, solo)
                        m = current["metrics"]
                        if best is None or rank(m) > rank(best["metrics"]):
                            best = current
                        if m["precision"] >= min_precision and (
                            best_p95 is None or (m["recall"], m["f1"], m["precision"]) >
                            (best_p95["metrics"]["recall"], best_p95["metrics"]["f1"],
                             best_p95["metrics"]["precision"])
                        ):
                            best_p95 = current
    # Prefer the simple baseline on ties or regression. Do not silently force a hybrid.
    selected = best if best and rank(best["metrics"]) > rank(baseline["metrics"]) else baseline
    return dict(selected=selected, standalone=baseline, priority=best,
                priority_max_recall_at_precision=best_p95,
                tested_priority=tested, nonempty_corroboration=eligible,
                high_gate=dict(min_precision=min_precision, min_predictions=min_high))


def evaluate(rows, configs):
    result, predictions = {}, [dict(id=r["id"], labels=r["labels"], categories={}) for r in rows]
    for category, config in configs.items():
        validate(config)
        truth = truth_mask(rows, category)
        mask, high, supported = 0, 0, 0
        for i, row in enumerate(rows):
            detected, reason = decide(row, config)
            if detected:
                mask |= 1 << i
            if reason == "standalone_high":
                high |= 1 << i
            elif reason == "corroborated":
                supported |= 1 << i
            predictions[i]["categories"][category] = dict(detected=detected, reason=reason)
        result[category] = dict(metrics=metrics(mask, truth, len(rows)),
                                high_branch=metrics(high, truth, len(rows)),
                                corroborated=metrics(supported, truth, len(rows)))
    exact = sum(all(v["detected"] == (k in row["labels"]) for k, v in row["categories"].items())
                for row in predictions)
    both = [r for r in predictions if set(configs).issubset(r["labels"])]
    return dict(categories=result, exact_label_sets=exact, n=len(rows),
                all_target_labels_detected=sum(all(v["detected"] for v in r["categories"].values())
                                               for r in both),
                all_target_labels_expected=len(both), predictions=predictions)


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def reject_overlap(development, holdout):
    for field in ("ids", "groups", "texts"):
        if set(development[field]) & set(holdout[field]):
            raise ValueError(f"Holdout overlaps development by {field}")
    if development["sha256"] == holdout["sha256"]:
        raise ValueError("Holdout equals development")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("calibrate")
    p.add_argument("--scores", type=Path, required=True)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--grid", type=int, default=21)
    p.add_argument("--min-precision", type=float, default=.95)
    p.add_argument("--min-high", type=int, default=10)
    p = sub.add_parser("evaluate")
    p.add_argument("--scores", type=Path, required=True)
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    rows, provenance = read_rows(args.scores)
    if args.command == "calibrate":
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        if not isinstance(spec, dict) or not spec:
            raise ValueError("Expected nonempty category specification")
        reports = {c: calibrate(rows, c, s, args.grid, args.min_precision, args.min_high)
                   for c, s in spec.items()}
        frozen = dict(schema=1, development=provenance,
                      spec_sha256=hashlib.sha256(args.spec.read_bytes()).hexdigest(),
                      categories={c: r["selected"]["config"] for c, r in reports.items()},
                      standalone={c: r["standalone"]["config"] for c, r in reports.items()},
                      priority_candidates={c: r["priority"]["config"] for c, r in reports.items()
                                           if r["priority"] is not None})
        report = dict(role="development_only", categories=reports,
                      selected_evaluation=evaluate(rows, frozen["categories"]))
        args.output.mkdir(parents=True, exist_ok=False)
        write(args.output / "detection-config.json", frozen)
        write(args.output / "report.json", report)
    else:
        frozen = json.loads(args.config.read_text(encoding="utf-8"))
        if frozen.get("schema") != 1 or not frozen.get("categories"):
            raise ValueError("Unsupported or empty configuration")
        reject_overlap(frozen["development"], provenance)
        report = dict(role="locked_holdout", scores_sha256=provenance["sha256"],
                      config_sha256=hashlib.sha256(args.config.read_bytes()).hexdigest(),
                      selected=evaluate(rows, frozen["categories"]),
                      standalone=evaluate(rows, frozen["standalone"]),
                      priority_candidates=evaluate(rows, frozen["priority_candidates"])
                      if frozen.get("priority_candidates") else None)
        args.output.mkdir(parents=True, exist_ok=False)
        write(args.output / "report.json", report)


if __name__ == "__main__":
    main()
