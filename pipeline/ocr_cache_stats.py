"""Counters attached to the existing durable OCR work item output."""

COUNTERS = ("ocr_cache_requests", "ocr_cache_hits", "ocr_cache_misses", "ocr_parser_calls")


def record_attempt(output, *, eligible, hit, called):
    """Count one completed processing attempt, not internal GET/lease retries."""
    increments = (eligible, eligible and hit, eligible and not hit, called)
    for key, increment in zip(COUNTERS, increments):
        output[key] = output.get(key, 0) + int(bool(increment))
