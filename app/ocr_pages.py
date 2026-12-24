"""Page plans and single-page OCR. Called only inside the parser sandbox."""
import io
from time import perf_counter
from subprocess import TimeoutExpired

from app.extraction import _pdf_ocr_regions, extract

PLAN_PAGE_LIMIT = 200
MAX_PAGES = 10_000
MAX_PIXELS = 25_000_000
MAX_REGIONS = 200


class PageWork:
    def __init__(self, target, max_pixels):
        self.target = target
        self.max_pixels = min(MAX_PIXELS, max_pixels)
        self.documents = []
        self.result = None
        self.started = perf_counter()

    def visit(self, data, name, *, pdf):
        leaf = len(self.documents)
        self.documents.append({"name": name, "pages": 0, "required": []})
        if self.target and leaf != self.target[0]:
            return "", "ANALYZED", {}
        try:
            if pdf:
                self.pdf(data, leaf)
            else:
                self.image(data, leaf)
        except (TimeoutExpired, TimeoutError):
            self.documents[leaf]["error"] = "engine_timeout"
        except MemoryError:
            self.documents[leaf]["error"] = "memory_limit"
        except Exception:
            self.documents[leaf]["error"] = "page_failed"
        return "", "PARTIAL", {"ocr_required": True}

    def pdf(self, data, leaf):
        import pymupdf

        manifest = self.documents[leaf]
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                manifest["error"] = "encrypted"
                return
            manifest["pages"] = len(doc)
            if len(doc) > MAX_PAGES:
                manifest["error"] = "page_limit"
                return
            if len(doc) > PLAN_PAGE_LIMIT and not self.target:
                # Probe long PDFs page by page. Native-only pages are cheap and
                # no whole-document text walk is needed to choose the sample.
                manifest["required"] = None
                return
            indexes = [self.target[1] - 1] if self.target else range(len(doc))
            for index in indexes:
                page = doc[index]
                native = page.get_text()
                regions = _pdf_ocr_regions(page, native, False)
                if self.target:
                    if len(regions) > MAX_REGIONS:
                        raise ValueError("Region limit")
                    # Bound both each pixmap and the total raster work on one page.
                    pixel_budget = self.max_pixels / max(1, len(regions))
                    if pixel_budget < 256:
                        raise ValueError("Pixel budget")
                    self.result = self.recognize(index + 1, (
                        page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=region, alpha=False).tobytes("png")
                        for region in regions
                        for scale in [min(2, (pixel_budget / ((region.width + 2) * (region.height + 2))) ** .5)]
                    ))
                    if len(doc) > PLAN_PAGE_LIMIT:
                        self.result["native"] = native
                elif regions:
                    manifest["required"].append(index + 1)

    def image(self, data, leaf):
        from PIL import Image

        manifest = self.documents[leaf]
        with Image.open(io.BytesIO(data)) as image:
            frames = getattr(image, "n_frames", 1)
            manifest["pages"] = frames
            if frames > MAX_PAGES:
                manifest["error"] = "page_limit"
                return
            if not self.target:
                if not leaf and frames == 1 and image.width * image.height <= self.max_pixels:
                    from app.image_fingerprints import fingerprints
                    try:
                        manifest.update(fingerprints(image))
                    except (OSError, ValueError, TypeError):
                        pass  # Optional fingerprint unavailable. Keep normal page OCR.
                manifest["required"] = [] if frames == 1 and image.size == (1, 1) else None
                return
            image.seek(self.target[1] - 1)
            # Refuse oversized source decoding before allocating pixel buffers.
            if image.width * image.height > MAX_PIXELS:
                manifest["error"] = "raster_limit"
                return
            if image.width * image.height > self.max_pixels:
                factor = (self.max_pixels / (image.width * image.height)) ** .5
                image.thumbnail((max(1, int(image.width * factor)), max(1, int(image.height * factor))))
            with io.BytesIO() as output:
                image.convert("RGB").save(output, format="PNG")
                self.result = self.recognize(self.target[1], [output.getvalue()])

    @staticmethod
    def recognize(page, rasters):
        from app.ocr import recognize

        return {"regions": [{"text": text, "record": record}
                            for text, record in (recognize(raster, page) for raster in rasters)]}


def run(data, name, options):
    target = options.get("target")
    max_pixels = options.get("max_pixels", 4_000_000)
    if type(max_pixels) is not int or not 1_000_000 <= max_pixels <= MAX_PIXELS:
        raise ValueError("Invalid raster limit")
    if target is not None and (not isinstance(target, list) or len(target) != 2 or
                               any(type(n) is not int for n in target) or
                               not 0 <= target[0] < 200 or not 1 <= target[1] <= MAX_PAGES):
        raise ValueError("Invalid OCR page")
    work = PageWork(target, max_pixels)
    _, _, details = extract(data, name, use_ocr=False, page_work=work)
    if target is not None:
        if work.result is not None:
            work.result["page_total_seconds"] = perf_counter() - work.started
            return work.result
        leaf = target[0]
        return {"error": (work.documents[leaf].get("error") if leaf < len(work.documents) else None)
                or "page_unavailable"}
    return {"documents": work.documents, "incomplete": bool(details.get("error"))}
