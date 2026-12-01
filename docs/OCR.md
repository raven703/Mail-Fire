# OCR providers

## Architecture

The existing `extraction.extract → ocr.complete → detection.detect` mail pipeline is unchanged.
Native extraction remains in `app.extraction`; OCR adapters only recognize raster pages.
`Setting[ocr]` stores `{enabled, provider}`. Default: RapidOCR. Each running OCR job
persists its configuration in its payload before processing its first attachment,
including on retry. There is no fallback, voting, or mixing of engines.
Disabling OCR affects new OCR jobs, not already running ones.
A failed/offline provider produces an explicit failure/partial result; other engines are never called.

## Supported engines (Ubuntu 26.04)

RapidOCR remains the default; its adapter, ONNX weights and numerical dependencies
are retained unchanged. Tesseract 5.5.0 is installed from signed Ubuntu resolute
packages with rus and eng data, in the existing OCR parser image. PaddleOCR and
PaddlePaddle are removed; saved Paddle selections are normalized to RapidOCR.

Surya 0.24.0 uses the existing local GGUF/projector and official llama.cpp binary.
The worker runs nonroot, network none, all capabilities dropped. Only loopback
inside its isolated namespace is available to llama-server; external requests
reach it through the bounded HTTP-to-Unix gateway. No network isolation change.

The manual test posts through /settings/ocr/ and the normal isolated /parse API.
Surya budgets: helper 620 s, gateway/client 650 s, frontend OCR route 680 s.
OCR failures log provider/stage/exception class, never document bytes or tokens.
Use scripts/native_offline.py to export current working image tags; it records
actual image IDs and checksums, including updated OCR/runtime/nginx/Surya images.
No preparation script or model download is needed for an incremental local build.

### Licensing — review before commercial deployment or redistribution

The selected code tag is GPL-3.0-or-later (`surya/LICENSE`). Model weights are
CC-BY-NC-SA-4.0 according to the selected tag's README, with the publisher's stated
commercial waiver only for organizations below BOTH $2M revenue over the most
recent 12 months and $2M lifetime VC/angel funding, and not competing with Datalab API.
Do not assume this waiver covers your organization. Larger/commercial deployments
outside those terms need permission/commercial licensing from the publisher.
Separate Docker packaging does not remove license obligations. Preserve notices and
provide corresponding source as required when distributing the image. The source
README is preserved in `surya/UPSTREAM-README.md`; consult legal counsel for your usage.
Upstream reference: https://github.com/datalab-to/surya/tree/v0.14.7

### Incremental build and offline export

Use the existing local accepted seeds, without pulling or resolving Python packages:

    docker compose --profile ocr-surya build ocr-parser web frontend ocr-surya
    python3 scripts/native_offline.py --help

Export selects the current working tags and writes exact image IDs/checksums.
Surya model files are embedded in its image; do not rerun model preparation.

### Diagnosis limitation

On 2026-12-01 both the pre-change Surya API and pre-change manual view recognized
Russian text. The reported historical failure was not reproduced. The old view
swallowed all errors; historical logs cannot establish its precise root cause.
Confirmed defects corrected here: the helper used a 120-second default although
inference permits 600 seconds; frontend read timeout was 210 seconds while the
client/gateway allow 650 seconds. These explain long-request failures, but are
not asserted to be the cause of the user's previous short/idle request.
The final manual test (Django HTTP middleware included) returned HTTP 200,
recognized Russian text and no error in 49.08 seconds. No isolation weakening.
