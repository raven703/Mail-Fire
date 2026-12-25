"""Small, JSON-safe inference diagnostics; no input text or exception payloads."""
from time import monotonic


class InferenceLimit(ValueError):
    def __init__(self, code, **metrics):
        super().__init__("Incomplete inference: " + code)
        self.code = code
        self.metrics = metrics


def failure(exc, text, started, *, input_chars=None):
    code = "inference_error"
    detail = {"input_chars": len(text) if input_chars is None else input_chars,
              "duration_ms": round((monotonic() - started) * 1000, 2)}
    if isinstance(exc, InferenceLimit):
        code = exc.code
        detail.update(exc.metrics)
    elif isinstance(exc, TimeoutError) or type(exc).__name__ in {"WorkerDeadlineExceeded", "SoftTimeLimitExceeded", "TimeoutExpired"}:
        code = "inference_timeout"
    elif isinstance(exc, MemoryError) or type(exc).__name__ == "OutOfMemoryError" or (
            isinstance(exc, RuntimeError) and any(mark in str(exc).lower()
                for mark in ("out of memory", "can't allocate memory", "cannot allocate memory"))):
        code = "inference_memory"
    return {"error": type(exc).__name__, "reason_code": code, "inference_diagnostics": detail}
