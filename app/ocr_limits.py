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


def sampled_pages(total):
    count = total if total <= 10 else 10 if total <= 30 else 15 if total <= 100 else 20
    if count <= 1:
        return list(range(1, total + 1))
    return [1 + (index * (total - 1) + (count - 1) // 2) // (count - 1) for index in range(count)]
