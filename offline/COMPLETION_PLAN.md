# Completed full-detector packaging — 2026-11-29

See VALIDATION.md for the actual full archive, SHA-256 and complete inventory.

Completed: confirmed Horizon upstream checkpoint; one-time authorized download of
FastEmbed dependency wheelhouse and registry-selected ONNX snapshot; separate
networkless semantic image build; unchanged runtime/neural image reuse; native
semantic Compose service; disabled DB detector flags with allowed deployment
gates; image/layer/privacy audit; archive readback/checksums; prior output retained.

Normal release command remains ./offline/build.sh. No application architecture
change or working deployment mutation was made. Local preparation artifacts stay
under dist/semantic-preparation and must be retained for subsequent offline builds.

Recipient next step: manually install/accept on a separate offline Linux amd64
host, upload reference documents and index them, then enable detectors via UI.
No automatic functional tests/inference/trial deployment are authorized here.
