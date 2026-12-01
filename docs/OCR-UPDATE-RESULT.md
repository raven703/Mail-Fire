# OCR working-image update — PR 52, 2026-12-01

Only runtime, OCR, Surya and nginx working tags rebuilt; only web, OCR-parser,
Surya worker/gateway and frontend recreated. Other container IDs unchanged.
No parallel stack or OCR container added. Existing model weights/heavy Python
packages reused locally. Only official Ubuntu Tesseract/system packages fetched.
Paddle models are absent from final OCR image; obsolete Python dependencies
removed while retaining overlapping OpenCV wheels needed by unchanged RapidOCR.

Final real Russian /parse tests:
- RapidOCR 3.10.0: ANALYZED, 38.67 s total; recognized Cyrillic with the same
  segmentation errors as before pruning (not a quality benchmark).
- Tesseract 5.5.0 rus+eng: ANALYZED, 6.21 s total; exact control sentence.
- Surya 0.24.0: ANALYZED, 47.87 s total; exact control sentence.
- Surya manual window through Django HTTP middleware: HTTP 200, exact sentence,
  no error, 49.08 s. Actual loopback llama-server process observed during OCR.

The originally reported Surya failure did NOT reproduce before or after changes.
A precise historical root cause cannot honestly be established from existing
logs (old view discarded exception details). Confirmed defects fixed: helper
120 s default versus 600 s inference and nginx 210 s versus client/gateway 650 s.
Safe stage/provider/error-class diagnostics now distinguish pre-inference failure.
No external network access added; network none/nonroot/cap_drop remain intact.

Two focused Tesseract adapter contract tests passed; mocked saved-Paddle fallback
passed. Compose all-profiles validation, syntax, git diff check and offline lock
consistency passed. No full regression, benchmarks, training or dependency/model
redownload. Export uses current working image tags/IDs; IDs are recorded in
ocr-working-images.json. Raw test/build/scan evidence: /home/user/mice-ocr-results.

Trivy 0.76.2 using existing offline vulnerability DB (no suppressions):

- runtime: {'MEDIUM': 49, 'LOW': 5}
- ocr: {'MEDIUM': 83, 'LOW': 9}
- surya: {'MEDIUM': 58, 'LOW': 5}
- nginx: {'MEDIUM': 39, 'LOW': 5}

All four: 0 Critical / 0 High; Medium/Low remain.
