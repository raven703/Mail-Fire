"""Real CPU OCR adapters. No model download is allowed during parsing."""

from functools import lru_cache
from importlib.metadata import version
from time import perf_counter

from app.config import settings


@lru_cache(maxsize=1)
def engine():
    backend = settings().ocr_backend
    if backend == "surya":
        from surya import RecognitionPredictor, SuryaInferenceManager
        return RecognitionPredictor(SuryaInferenceManager())
    if backend == "rapidocr":
        from pathlib import Path

        import rapidocr
        from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

        return RapidOCR(
            params={
                "Global.log_level": "critical",
                "Rec.model_path": str(
                    Path(rapidocr.__file__).parent / "models" / "cyrillic_PP-OCRv5_rec_mobile.onnx"
                ),
                "Rec.lang_type": LangRec.CYRILLIC,
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.model_type": ModelType.MOBILE,
                "EngineConfig.onnxruntime.intra_op_num_threads": 1,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            }
        )
    raise RuntimeError("OCR backend disabled or unavailable")


def recognize(data, page=1):
    started = perf_counter()
    if settings().ocr_backend == "rapidocr":
        predictor = engine()
        initialized = perf_counter()
        result = predictor(data)
        blocks = [
            {"text": str(text), "confidence": float(score), "box": box.tolist(), "page": page}
            for text, score, box in zip(
                result.txts or [], result.scores or [], result.boxes if result.boxes is not None else []
            )
        ]
    elif settings().ocr_backend == "surya":
        import io
        from PIL import Image
        from bs4 import BeautifulSoup

        with Image.open(io.BytesIO(data)) as image:
            result = engine()([image.convert("RGB")])[0]
        if any(block.error for block in result.blocks):
            raise RuntimeError("Surya failed to recognize a document block")
        if not result.blocks:
            raise RuntimeError("Surya returned no document blocks; recognition is unverified")
        blocks = [{"text": BeautifulSoup(block.html, "html.parser").get_text(separator="\n", strip=True),
                   "confidence": block.confidence, "box": block.polygon, "page": page}
                  for block in sorted(result.blocks, key=lambda block: block.reading_order)
                  if not block.skipped]
    elif settings().ocr_backend == "tesseract":
        import csv
        import io
        import os
        import subprocess

        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "rus+eng", "tsv"],
            input=data, capture_output=True, timeout=min(80, float(os.environ.get("MICE_OCR_PROCESS_WALL_SECONDS", "80"))), check=True,
        )
        blocks = []
        for row in csv.DictReader(io.StringIO(result.stdout.decode("utf-8")), delimiter="\t", quoting=csv.QUOTE_NONE):
            if not row["text"].strip() or float(row["conf"]) < 0:
                continue
            x, y, w, h = (int(row[key]) for key in ("left", "top", "width", "height"))
            blocks.append({"text": row["text"], "confidence": min(1., max(0., float(row["conf"]) / 100)),
                           "box": [[x, y], [x+w, y], [x+w, y+h], [x, y+h]], "page": page})
    else:
        raise RuntimeError("OCR backend disabled or unavailable")
    backend = settings().ocr_backend
    if backend == "tesseract":
        engine_version = subprocess.check_output(["tesseract", "--version"], timeout=5, text=True).splitlines()[0].split()[1]
    else:
        engine_version = version("surya-ocr" if backend == "surya" else backend)
    return (" " if backend == "tesseract" else "\n").join(b["text"] for b in blocks), {
        "backend": backend, "engine": backend, "version": engine_version,
        "model": {"surya": "surya-ocr-2.5",
                  "rapidocr": "cyrillic_PP-OCRv5_rec_mobile", "tesseract": "rus+eng"}[backend],
        "page": page, "seconds": perf_counter() - started, "blocks": blocks,
        **({"init_seconds": initialized - started, "inference_seconds": perf_counter() - initialized} if backend == "rapidocr" else {}),
    }
