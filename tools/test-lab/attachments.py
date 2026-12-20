"""Small, deterministic synthetic documents. No macros, active links or payloads."""

import io
import zipfile
import textwrap


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in sorted(files.items()):
            item = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(item, content)
    return output.getvalue()


def office(kind, text):
    # Use the same document libraries as MICE, normalizing ZIP metadata afterwards.
    output = io.BytesIO()
    if kind == "docx":
        from docx import Document
        document = Document()
        document.add_paragraph(text)
        document.save(output)
    elif kind == "xlsx":
        from openpyxl import Workbook
        document = Workbook()
        document.active.append([text])
        document.save(output)
    else:
        from pptx import Presentation
        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[1])
        slide.shapes.title.text = text
        document.save(output)
    with zipfile.ZipFile(output) as bundle:
        files = {name: bundle.read(name) for name in bundle.namelist()}
    # Libraries write wall-clock timestamps to core properties.
    for name in ("docProps/core.xml",):
        if name in files:
            import re
            files[name] = re.sub(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", b"2026-01-01T00:00:00Z", files[name])
    return archive(files)


KINDS = ("pdf", "docx", "xlsx", "pptx", "png", "scan", "zip", "eml", "corrupt", "encrypted")


def document(kind, text):
    import fitz
    from PIL import Image, ImageDraw, ImageFont

    if kind in {"docx", "xlsx", "pptx"}:
        return f"document.{kind}", "application/octet-stream", office(kind, text)
    if kind == "corrupt":
        return "damaged.pdf", "application/pdf", b"%PDF-1.7\nTRUNCATED SYNTHETIC DOCUMENT\n"
    if kind == "eml":
        from email.message import EmailMessage
        from email import policy
        message = EmailMessage(policy=policy.SMTP)
        message["From"], message["To"] = "service@lab.invalid", "archive@lab.invalid"
        message["Subject"] = "Synthetic enclosed message"
        message.set_content(text)
        return "enclosed.eml", "message/rfc822", message.as_bytes()
    if kind == "zip":
        return "documents.zip", "application/zip", archive({"synthetic.txt": text.encode()})
    font = ImageFont.truetype("DejaVuSans.ttf", 28)
    lines = ["SYNTHETIC TEST DOCUMENT"]
    for paragraph in text.splitlines():
        lines.extend(textwrap.wrap(paragraph, width=76))
    image = Image.new("RGB", (1800, max(400, 90 + len(lines) * 40)), "white")
    ImageDraw.Draw(image).text((40, 40), "\n".join(lines), font=font, spacing=8, fill="black")
    output = io.BytesIO()
    image.save(output, format="PNG")
    if kind == "png":
        return "document.png", "image/png", output.getvalue()
    pdf = fitz.open()
    page = pdf.new_page()
    if kind == "scan":
        page.insert_image(fitz.Rect(15, 15, 580, 15 + 565 * image.height / image.width), stream=output.getvalue())
    else:
        page.insert_font(fontname="dejavu", fontfile=font.path)
        if page.insert_textbox(fitz.Rect(35, 35, 560, 800), text, fontname="dejavu") < 0:
            raise ValueError("Synthetic PDF text exceeds page")
        pdf.subset_fonts()
    options = {"no_new_id": True, "deflate": True}
    if kind == "encrypted":
        options.update(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="test-lab-owner", user_pw="test-lab-only")
    data = pdf.tobytes(**options)
    pdf.close()
    return f"{kind}.pdf", "application/pdf", data