# Full offline packaging completed — 2026-11-29

Archive: `/home/user/Mice-offline-auto/dist/MICE-offline-linux-amd64.tar.gz`
Size: 6,791,922,848 bytes (6.33 GiB).
SHA-256: `e9cce5efa831776248c62fa43e43f0ebac260dfe5f2d7a9b7d621d09483e18d8`.

Previous reduced archive retained:
`/home/user/Mice-offline-auto/dist/MICE-offline-linux-amd64.previous-20261129T163650Z-666156.tar.gz`
SHA-256: `a415faf0d87dc7ce34a161eda64143a0101522953982581e5ed88a34ce1deded`.

## Technical results

- 9 pinned release images; 100 distinct layers: checksums/privacy path audit passed.
- Archive completely read back; all packaged file SHA-256 values matched.
- 202 allowlisted configuration objects exported in READ ONLY transactions.
- 5 inference artifacts: 2 RuBERT, 2 SetFit, 1 TF-IDF; binary files stored once.
- Horizon included once as allowlisted verified upstream files, read-only bind.
- Semantic FastEmbed cache included once inside the new semantic release image.
- Dependency METADATA inspected in saved neural/semantic layers; torch,
  transformers, tokenizers, fastembed 0.9.1 and onnxruntime files present.
- 20 native Compose services including semantic (previous deployment has 19).
- Offline Horizon/Semantic gates true; imported detector flags both false.
- No user reference documents or indexes copied; recipient supplies/indexes them.
- External LLM not included; its deployment gate false.
- No functional tests, model imports, inference, trial installation, production
  migrations, volume copies, settings updates or restarts performed.

Only Semantic dependencies/model were downloaded once with explicit permission.
Horizon and all heavy existing images/dependencies were reused, not downloaded.
The native prepare_embeddings.py is NOT executed because it performs inference;
the packaging adapter downloads registry-selected files without loading a model.
Wheelhouse, pinned model revision and hashes remain in dist/semantic-preparation.
Normal build.sh is network-free; image build network is none and pull is false.

## Images

- `mice-offline-release/runtime:3461fe6012b4afaf6bc7`
  `sha256:382dcc7634364be8422155f60df5d93a8bdfbae78802f16f5013777c40c9ee52`
- `mice-offline-release/converter:11cf44d3c60b50f0909c`
  `sha256:11cf44d3c60b50f0909c458b4203f535814918b8da61fd6a4daa5206b4564972`
- `mice-offline-release/db:b513c48566e4777cd337`
  `sha256:b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd`
- `mice-offline-release/frontend:72d64b71097ca5b6837d`
  `sha256:72d64b71097ca5b6837d893cf78fd82d0c42163fc10929b7759c08e34c047bd3`
- `mice-offline-release/neural:60c0ea14c2e902edc5c7`
  `sha256:3b513ae1e894ef095da23bb02e800791a1e88ff59d79aeb03757b0fcb5e4e9b8`
- `mice-offline-release/ocr-parser:38b2a6f411a2599c7cdd`
  `sha256:38b2a6f411a2599c7cdda4f52d2ea24e148de419ce01e8a0cc5dbd23df73bcfa`
- `mice-offline-release/parser:40506a95f2cfb0bd93c5`
  `sha256:40506a95f2cfb0bd93c5240eaaabc53a78118514ccf2788b6a1e6925015a7ece`
- `mice-offline-release/rabbitmq:a3afd4d8dcae7d2baccc`
  `sha256:a3afd4d8dcae7d2baccc92500da74516057ed3babb7d37cf405715bb7c798660`
- `mice-offline-release/semantic:f641303e7de798855f7c`
  `sha256:9944700ea32f1fe7b347fb1ce5d21f9bb9d08dfc658d3bf7808b8da1c6cff5cd`

Only semantic was newly created; all other 8 images reused unchanged.

## Models

- rubert: `66d3a4369dea7962944c6b0452749c6eccb429bd6214aeea2daa24c38ce37123` (108745353 bytes)
- setfit: `58bc941463ee873713016e0366a724aa36d6cc4ce90af19a69584ced6ea95f76` (108754730 bytes)
- tfidf: `63da6192db76315996800c19ced1f4b6d602cf20b4dc277d0624fc1118e69cfb` (3545012 bytes)
- rubert: `8617ba0545f07ebb0bcddff32e03c72632314f150fb9889ce9907f639eaa0dbf` (108744654 bytes)
- setfit: `442e46eec0bb9ddf4590e24103404e084dba1f0e3a1ad1070deb60c900cbf196` (108755992 bytes)
{
  "engine": "horizon",
  "required": true,
  "model": "Horizon-Labs/multilingual-zeroshot-base",
  "revision": "a9a5a24e58c794a0f7532d3de842236435a9ae22",
  "target": "/opt/horizon",
  "files": {
    "config.json": "2e2548d8faeda02604825e6cbb545fdd9a7a6e27805e1748dd6963459ab997d6",
    "model.safetensors": "9c3f0e6138983c703a30a95e006b881225af39463b9f8cd5532e71999b1a1e73",
    "tokenizer.json": "aebee76d0312011b0d73b08a255d4d11d25c83e9639324870c7b916ea102e13e",
    "tokenizer_config.json": "1d2f82c1341a79748e00efe82e67690f99d00b3c2a894f2b23128fd9d3519da3",
    "special_tokens_map.json": "baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351"
  },
  "format": "safetensors/ModernBertForSequenceClassification",
  "activation_default": false
}

{
  "engine": "semantic",
  "required": true,
  "model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
  "revision": "faf4aa4225822f3bc6376869cb1164e8e3feedd0",
  "repository": "Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q",
  "files": {
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/snapshots/faf4aa4225822f3bc6376869cb1164e8e3feedd0/config.json": "c8ec081fdad2df991bf5abbf18418fec7a5cdaa421f60ffb060a30040b8c376f",
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/snapshots/faf4aa4225822f3bc6376869cb1164e8e3feedd0/model_optimized.onnx": "634d0f66c29dc934c8fa72b8a4fe91dd4d420a22f1d82a241058d4316e659a99",
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/snapshots/faf4aa4225822f3bc6376869cb1164e8e3feedd0/tokenizer.json": "fa685fc160bbdbab64058d4fc91b60e62d207e8dc60b9af5c002c5ab946ded00",
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/snapshots/faf4aa4225822f3bc6376869cb1164e8e3feedd0/tokenizer_config.json": "0666eebf692422757e1dddf3c9fb1ded73ba3dc726c5828671fc89e45bf3609f",
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/snapshots/faf4aa4225822f3bc6376869cb1164e8e3feedd0/special_tokens_map.json": "8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835",
    "models--Qdrant--paraphrase-multilingual-MiniLM-L12-v2-onnx-Q/refs/main": "f5719ccbb70b50cf31f07542d53c3f498e8ee4f420527130b74c666f8dd80860"
  },
  "storage": "image",
  "target": "/opt/embedding-models",
  "activation_default": false
}

{
  "engine": "rapidocr",
  "required": true,
  "storage": "image",
  "files": [
    "app/.venv/lib/python3.12/site-packages/rapidocr/models/PP-OCRv6_det_small.onnx",
    "app/.venv/lib/python3.12/site-packages/rapidocr/models/PP-OCRv6_rec_small.onnx",
    "app/.venv/lib/python3.12/site-packages/rapidocr/models/ch_ppocr_mobile_v2.0_cls_mobile.onnx",
    "app/.venv/lib/python3.12/site-packages/rapidocr/models/cyrillic_PP-OCRv5_rec_mobile.onnx"
  ]
}

## Limits

Packaging verifies content and metadata, not successful model execution. Offline
installation and application acceptance remain manual on the recipient host.
Semantic needs recipient reference documents and native indexing. Horizon needs
native hypothesis rules and a supported CPU/GPU setting. Detector UI toggles
control activation; allowed deployment gates alone do not enable detection.
Retain the wheel/model preparation cache for future offline rebuilds after source
updates. Images are keyed by source/dependency/recipe content; configuration export
and Docker save/archive are repeated, rather than cached stale production data.
No byte-identical archive guarantee across snapshot/timestamp changes is claimed.
