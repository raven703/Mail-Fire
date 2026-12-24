"""Small raster fingerprints. Only the exact digest is eligible for OCR reuse."""
from functools import lru_cache
from hashlib import sha256
from math import cos, pi
from statistics import median
from struct import pack

MAX_PIXELS = 1_000_000


@lru_cache(maxsize=1)
def basis():
    return tuple(tuple(cos(pi * (x + .5) * k / 32) for x in range(32)) for k in range(8))


def phash(rgb):
    """Low 8x8 DCT coefficients of a 32x32 luminance thumbnail."""
    from PIL import Image

    raw = rgb.convert("L").resize((32, 32), Image.Resampling.LANCZOS).tobytes()
    if max(raw) - min(raw) < 8:
        return None  # Flat swatches have no useful perceptual signature.
    rows = [raw[i:i + 32] for i in range(0, 1024, 32)]
    projected = [[sum(a * b for a, b in zip(vector, row)) for row in rows] for vector in basis()]
    coefficients = [sum(a * b for a, b in zip(vector, line)) for vector in basis() for line in projected]
    threshold = median(coefficients)
    bits = sum(1 << i for i, value in enumerate(coefficients) if value > threshold)
    return f"{bits:016x}"


def fingerprints(image):
    if image.width * image.height > MAX_PIXELS or image.size == (1, 1):
        return {}
    if getattr(image, "n_frames", 1) != 1:
        return {}
    # Use the same RGB conversion as PageWork.image, including hidden RGB.
    # Preserve transparency separately so distinct alpha masks never collapse.
    rgb = image.convert("RGB")
    digest = sha256(pack(">II", *image.size))
    digest.update(rgb.tobytes())
    digest.update(image.convert("RGBA").getchannel("A").tobytes())
    return {"pixel_sha256": digest.hexdigest(), "phash": phash(rgb)}
