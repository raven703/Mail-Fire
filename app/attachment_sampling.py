"""Bounded deterministic attachment sampling, without changing source offsets."""
import os


def model_window_limit():
    # Unset outside Compose means full legacy behavior (including training/tests).
    try:
        value = int(os.getenv("MICE_ATTACHMENT_MODEL_WINDOWS", "0"))
        return value if 0 <= value <= 24 else 0
    except ValueError:
        return 0


def select_indexes(total, limit, priority=()):
    if total <= 0 or limit <= 0:
        return []
    if total <= limit:
        return list(range(total))
    if limit == 1:
        return [0]
    # Keep both document boundaries, then evidence-bearing windows, then
    # distribute the remaining work through the entire document.
    uniform = [(i * (total - 1) + (limit - 1) // 2) // (limit - 1) for i in range(limit)]
    selected = list(dict.fromkeys([0, total - 1, *priority, *uniform]))
    return sorted([i for i in selected if 0 <= i < total][:limit])


def token_windows(encoded, limit, priority=()):
    windows = encoded["windows"]
    if not limit or len(windows) <= limit:
        return list(range(len(windows)))
    spans = [(s["start"], s["end"]) for s in priority]
    marked = []
    for index, window in enumerate(windows):
        tokens = [i for i in window["token_indices"] if i >= 0]
        if tokens:
            left, right = encoded["offsets"][tokens[0]][0], encoded["offsets"][tokens[-1]][1]
            if any(a < right and b > left for a, b in spans):
                marked.append(index)
    return select_indexes(len(windows), limit, marked)
