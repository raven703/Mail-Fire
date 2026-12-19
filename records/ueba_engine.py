"""Small CPU-only robust statistics and classical random isolation trees.

The result is a relative anomaly score, not a probability of malicious intent.
Only prior, eligible daily observations belong in the reference sample.
"""
import math
import random
from statistics import median
from functools import lru_cache

FEATURES = {
    "outgoing": ("Исходящие письма", "писем", 10, 100),
    "external_outgoing": ("Письма внешним адресатам", "писем", 5, 50),
    "external_contacts": ("Внешние корреспонденты", "адресов", 3, 25),
    "new_external": ("Новые внешние корреспонденты", "адресов", 3, 15),
    "attachment_bytes": ("Объём исходящих вложений", "байт", 1024 * 1024, 100 * 1024 * 1024),
    "off_hours": ("Поступление исходящих вне рабочего времени", "писем", 3, 20),
    "dlp": ("Исходящие письма с DLP-инцидентами", "писем", 1, 5),
}
VECTOR_FIELDS = tuple(FEATURES)
SENSITIVITIES = {"low": 6.0, "medium": 4.0, "high": 2.5}


def quantile(values, q):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def default_detectors():
    return {key: {"enabled": True, "mode": "auto", "sensitivity": "medium", "threshold": spec[3]}
            for key, spec in FEATURES.items()}


def robust_bound(samples, key, sensitivity):
    values = [max(0, float(row.get(key, 0))) for row in samples
              if (key != "new_external" or row.get("new_external_known"))
              and (key not in {"new_external", "external_contacts"} or not row.get("peer_overflow"))]
    if len(values) < 7:
        return None
    center = median(values)
    mad = median(abs(value - center) for value in values)
    floor = FEATURES[key][2]
    # The upper empirical quantile protects repeatedly observed legitimate
    # volume patterns, while median/MAD resist individual spikes.
    bound = max(float(floor), quantile(values, 0.95),
                center + SENSITIVITIES[sensitivity] * max(1.0, 1.4826 * mad))
    return {"median": round(center, 2), "threshold": round(bound, 2), "count": len(values)}


def statistical_signals(current, samples, config, baseline_kind="individual"):
    signals, baseline = [], {}
    for key, (_, unit, _, default_threshold) in FEATURES.items():
        options = config.get(key, {})
        if not options.get("enabled", True):
            continue
        mode = options.get("mode", "auto")
        sensitivity = options.get("sensitivity", "medium")
        stats = robust_bound(samples, key, sensitivity)
        manual = options.get("threshold", default_threshold)
        observed = current.get(key, 0)
        if key == "new_external" and not current.get("new_external_known"):
            continue
        if key in {"new_external", "external_contacts"} and current.get("peer_overflow"):
            continue
        if stats:
            baseline[key] = stats
        auto_hit = mode in {"auto", "combined"} and stats and observed > stats["threshold"]
        manual_hit = mode in {"manual", "combined"} and observed > manual
        if auto_hit or manual_hit:
            thresholds = ([stats["threshold"]] if auto_hit else []) + ([manual] if manual_hit else [])
            limit = min(thresholds)
            # Monotonic ordinal severity, not calibrated risk probability.
            score = min(100, round(50 + 25 * math.log2(max(1, observed / max(1, limit)))))
            signals.append({"detector": key, "engine": "statistics", "score": score,
                            "details": {"observed": observed, "threshold": limit, "unit": unit,
                                        "mode": mode, "reference": baseline_kind if auto_hit else "manual",
                                        "median": stats["median"] if stats else None,
                                        "reference_days": stats["count"] if stats else 0}})
    return signals, baseline


@lru_cache(maxsize=256)
def path_adjustment(n):
    if n <= 1:
        return 0.0
    # Expected unsuccessful search length in a binary search tree.
    harmonic = sum(1 / k for k in range(1, n))
    return 2 * harmonic - 2 * (n - 1) / n


def vector(values):
    # Counts and byte quantities have different scales. Monotonic log transform
    # bounds numerical extremes; incoming traffic never enters this vector.
    base = tuple(math.log1p(max(0, float(values.get(key, 0)))) for key in VECTOR_FIELDS)
    outgoing = max(1, values.get("outgoing", 0))
    contacts = max(1, values.get("external_contacts", 0))
    # Conditional rates reveal a rare combination even if each absolute
    # volume is common. Do not mix incoming counts into the active vector.
    rates = (values.get("external_outgoing", 0) / outgoing,
             values.get("external_contacts", 0) / outgoing,
             values.get("new_external", 0) / contacts,
             values.get("attachment_bytes", 0) / outgoing,
             values.get("off_hours", 0) / outgoing,
             values.get("dlp", 0) / outgoing)
    return base + tuple(math.log1p(max(0, float(value))) for value in rates)


def make_tree(rows, depth, limit, rng):
    n = len(rows)
    if n <= 1 or depth >= limit:
        return (n,)
    bounds = [(min(column), max(column)) for column in zip(*rows)]
    choices = [i for i, (low, high) in enumerate(bounds) if high > low]
    if not choices:
        return (n,)
    i = rng.choice(choices)
    lo, hi = bounds[i]
    cut = lo + rng.random() * (hi - lo)
    left, right = [], []
    for row in rows:
        (left if row[i] < cut else right).append(row)
    if not left or not right:
        return (n,)
    return (i, cut, make_tree(left, depth + 1, limit, rng), make_tree(right, depth + 1, limit, rng))


def tree_path(tree, row, depth=0):
    if len(tree) == 1:
        return depth + path_adjustment(tree[0])
    i, cut, left, right = tree
    return tree_path(left if row[i] < cut else right, row, depth + 1)


def forest_signals(current, history, *, sensitivity="medium", reference="individual"):
    """Train a bounded deterministic forest on eligible past vectors only."""
    if len(history) < 20 or current.get("peer_overflow") or not current.get("new_external_known"):
        return [], {"status": "collecting", "reference_days": len(history)}
    rows = [vector(row) for row in history[-512:] if not row.get("peer_overflow") and row.get("new_external_known")]
    if len(rows) < 20:
        return [], {"status": "collecting", "reference_days": len(rows)}
    # Degenerate data cannot support a multivariate isolation model. Keep the
    # explainable statistical detectors active instead of manufacturing a hit.
    if len(set(rows)) < 3:
        return [], {"status": "insufficient_variation", "reference_days": len(rows)}
    rng = random.Random(20261219)
    size = min(64, max(12, int(len(rows) * .75)))
    depth = math.ceil(math.log2(size))
    forest = []
    for _ in range(32):
        indices = rng.sample(range(len(rows)), size)
        forest.append((make_tree([rows[i] for i in indices], 0, depth, rng), set(indices)))
    trees = [tree for tree, _ in forest]
    norm = path_adjustment(size)

    def raw(row, chosen):
        return 2 ** (-(sum(tree_path(tree, row) for tree in chosen) / len(chosen)) / norm)

    # Calibrate with observations omitted from each tree where possible.
    scores = []
    for i, row in enumerate(rows):
        omitted = [tree for tree, sample in forest if i not in sample]
        scores.append(raw(row, omitted or trees))
    margin = {"low": .04, "medium": .015, "high": .0}[sensitivity]
    threshold = max(.53, quantile(scores, .95) + margin)
    observed = raw(vector(current), trees)
    state = {"status": "ready", "reference_days": len(rows), "raw_score": round(observed, 4),
             "threshold": round(threshold, 4), "trees": len(trees)}
    if observed <= threshold:
        return [], state
    score = min(100, round(50 + 50 * (observed - threshold) / max(.05, 1 - threshold)))
    return [{"detector": "isolation_forest", "engine": "isolation_forest", "score": score,
             "details": {**state, "reference": reference,
                         "observed": {key: current.get(key, 0) for key in VECTOR_FIELDS},
                         "features": [FEATURES[key][0] for key in VECTOR_FIELDS]}}], state
