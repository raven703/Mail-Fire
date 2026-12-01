# Surya PDF dependency fix — 2026-12-01

Confirmed cause: the standalone Surya upstream dependency lock omitted MICE's
PDF rasterizer. `app.extraction.extract()` imports `pymupdf` before PDF inference;
absence returned FAILED/error=ModuleNotFoundError, so llama.cpp was never invoked.
Prior PNG-only checks did not cover this path.

Added PyMuPDF 2.1 exactly matching requirements.parser.lock/uv.lock, its companion
packages and missing declared dependencies. Existing Pillow, BeautifulSoup and
NumPy retained. `uv pip check`: 42 packages compatible. Build imports/rasterizes
a PDF and checks dependency compatibility. No model or Python package downloaded:
exact distributions copied from the pre-existing local uv archive cache.

Only Surya image rebuilt; only ocr-surya and ocr-surya-gateway recreated.
network none/nonroot/cap_drop/loopback-only policy unchanged.

Real tests through records.ocr_settings.page (normal preview, upload, /parse,
isolated inference and template rendering; only render intercepted to capture
result, no parser or OCR mocks):

- PNG: HTTP 200, ANALYZED, exact Russian sentence, 40.57 s.
- JPEG: HTTP 200, ANALYZED, exact Russian sentence, 33.73 s.
- Two-page raster PDF: HTTP 200, ANALYZED, both pages recognized, 40.76 s.

Offline export records the current working image ID and document dependency lock.
To stage cached dependencies on a build host without downloads:

    python3 scripts/prepare_surya_document_packages.py /absolute/path/document-packages
    MICE_SURYA_PACKAGE_CACHE=/absolute/path/document-packages docker compose --profile ocr-surya build ocr-surya

Full recipe surya/Dockerfile also includes document pins. No full regression run.
Evidence: /home/user/mice-surya-pdf-results.
