"""Shared deadlines for the parser, gateway and OCR clients."""
import os


def cpu_seconds(provider):
    default = 1200 if provider == "surya" else 90
    return positive(f"MICE_OCR_{provider.upper()}_CPU_SECONDS", default, default)


def wall_seconds(provider):
    default = 620 if provider == "surya" else 120
    return positive(f"MICE_OCR_{provider.upper()}_WALL_SECONDS", default, default)


def positive(key, default, maximum):
    value = int(os.environ.get(key, default))
    if not 1 <= value <= maximum:
        raise ValueError(f"{key} must be within 1–{maximum}")
    return value


def request_seconds(provider, page_seconds=None):
    wait = float(os.environ.get("MICE_OCR_SLOT_WAIT_SECONDS", "5"))
    return min(wall_seconds(provider), page_seconds or wall_seconds(provider)) + wait + 10


def sampled_pages(total, mode="adaptive", required=None, limit=15):
    if mode == "fast":
        count = total if total <= 3 else 2 if total <= 30 else 3 if total <= 100 else 4
    else:
        count = min(limit, total if total <= 5 else 5 if total <= 20 else 7 if total <= 50 else 10 if total <= 100 else 15)
    pages = list(range(1, total + 1)) if required is None else sorted(required)
    count = min(count, len(pages))
    if count <= 1:
        return pages[:count]
    return [pages[(i * (len(pages) - 1) + (count - 1) // 2) // (count - 1)] for i in range(count)]
