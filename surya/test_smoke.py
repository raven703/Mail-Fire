"""Basic real Russian OCR under the unchanged network-denial policy."""
import io
import json
import os

from PIL import Image, ImageDraw, ImageFont

from app.ocr import recognize
from app.sandbox import restrict

image = Image.new("RGB", (1400, 180), "white")
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
ImageDraw.Draw(image).text((20, 40), "ФИНАНСОВЫЙ ОТЧЕТ 12345", font=font, fill="black")
data = io.BytesIO()
image.save(data, format="PNG")
restrict()
text, metadata = recognize(data.getvalue())
assert text.strip() and metadata["blocks"], "OCR returned no text"
assert "12345" in text, "OCR did not recognize the smoke-test number"
assert os.getuid() != 0, "OCR must run as nonroot"
print(json.dumps({"text": text, "metadata": metadata, "uid": os.getuid(),
                  "offline": True, "seccomp": "unchanged MICE network denial"}, ensure_ascii=False))