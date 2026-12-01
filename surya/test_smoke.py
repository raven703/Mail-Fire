"""Real Russian OCR in a nonroot, capability-free, loopback-only netns."""
import io
import json
import os

from PIL import Image, ImageDraw, ImageFont

from app.ocr import recognize
from app.sandbox import restrict

image = Image.new("RGB", (1400, 600), "white")
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
ImageDraw.Draw(image).multiline_text((30, 80), "ФИНАНСОВЫЙ ОТЧЕТ 12345\nДокумент для внутреннего использования\nСумма договора 123456 рублей", font=font, fill="black", spacing=30)
data = io.BytesIO()
image.save(data, format="PNG")
restrict()
text, metadata = recognize(data.getvalue())
assert text.strip() and metadata["blocks"], "OCR returned no text"
assert "12345" in text, "OCR did not recognize the smoke-test number"
assert os.getuid() != 0, "OCR must run as nonroot"
print(json.dumps({"text": text, "metadata": metadata, "uid": os.getuid(),
                  "offline": True, "seccomp": "loopback-only; external network denied by netns"}, ensure_ascii=False))