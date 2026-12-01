"""Real offline OCR and model integrity; no model training or downloads."""
import hashlib
import io
import json
import runpy
from pathlib import Path

import torch
from PIL import Image, ImageDraw, ImageFont

runpy.run_path("/app/verify_models.py")
assert torch.ones(3).sum().item() == 3
image = Image.new("RGB", (900, 180), "white")
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 42)
ImageDraw.Draw(image).text((25, 45), "MICE security 12345", font=font, fill="black")
buffer = io.BytesIO()
image.save(buffer, format="PNG")
from app.ocr import recognize

text, metadata = recognize(buffer.getvalue())
assert "12345" in text, text
assert metadata["backend"] == "surya"
hashes = {}
for path in sorted(Path("/opt/surya-models").rglob("*")):
    if path.is_file():
        hashes[str(path.relative_to("/opt/surya-models"))] = hashlib.file_digest(path.open("rb"), "sha256").hexdigest()
print(json.dumps({"text": text, "model_hashes": hashes, "torch": torch.__version__}, sort_keys=True))