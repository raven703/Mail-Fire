# Packaging result — 2026-11-29

Status: **archive created and technically verified**. No offline installation or
application functional certification was performed, as requested by the user.

- Archive: `/home/user/Mice-offline-auto/dist/MICE-offline-linux-amd64.tar.gz`
- Size: 5,357,664,297 bytes (4.99 GiB).
- SHA-256: `a415faf0d87dc7ce34a161eda64143a0101522953982581e5ed88a34ce1deded`
- 8 release images, 97 distinct layers: digest and prohibited-path audits passed.
- 202 allowlisted fixture objects, exported READ ONLY.
- Five selected inference artifacts: 2 RuBERT, 2 SetFit, 1 TF-IDF, binary files
  stored once with per-file SHA-256. Neural artifact ZIP integrity/weights checked.
- RapidOCR detector, Cyrillic recognizer and classifier weights present in OCR image.
- Horizon, Semantic and LLM are disabled in deployed flags; weights absent and
  explicitly not included. Enabling these requires separately supplied local models.
- Final archive read back completely; all packaged file SHA-256 values matched.
- No pytest/unittest, application/library/model startup, inference, test containers,
  trial deployment, production migrations or DB writes performed.
- Working container IDs/images/start times unchanged against prior inventory.

## Release images (full local immutable IDs)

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

## Model artifact checksums

- rubert: `66d3a4369dea7962944c6b0452749c6eccb429bd6214aeea2daa24c38ce37123` (108745353 bytes)
- setfit: `58bc941463ee873713016e0366a724aa36d6cc4ce90af19a69584ced6ea95f76` (108754730 bytes)
- tfidf: `63da6192db76315996800c19ced1f4b6d602cf20b4dc277d0624fc1118e69cfb` (3545012 bytes)
- rubert: `8617ba0545f07ebb0bcddff32e03c72632314f150fb9889ce9907f639eaa0dbf` (108744654 bytes)
- setfit: `442e46eec0bb9ddf4590e24103404e084dba1f0e3a1ad1070deb60c900cbf196` (108755992 bytes)

## Limitations

No claim of successful installation/inference is made. Acceptance on a separate
Linux amd64 offline host is delegated to the recipient. Python/base layer lineage
matches the installed dependency donors, but native import/runtime compatibility
was not functionally tested. No production reference documents are exported.
Training workers/services are not included. Packaging is offline and uses existing
local base/donor/service images; it cannot bootstrap missing dependencies from
nothing. Reproducibility means pinned recorded content/selection, not byte-identical
timestamps across configuration snapshots.

The first attempt used an older already-loaded audit implementation and correctly
refused publication for OCI index/config identity mismatch. The next attempt
refused publication because unordered Docker mount lists compared unequal. The
current implementation resolves OCI index identities and sorts mounts by target;
neither fix bypasses digest/privacy checks. Final build completed successfully.
