# ONNX Runtime FP32 inference

The architecture of a model (RuBERT, RuBERT Multitask, SetFit) and its training
artifact remain unchanged. PyTorch is the default for all existing model rows.
The model metrics page adds only the inference backend selector and an explicit
export/validation action. The selected graph is separate, content-addressed,
bound to the source SHA-256, cached per worker, and never substituted for the
source SHA used by existing rules. No FP16, INT8 or implicit fallback.

The export job runs only on the neural worker. MICE automatically selects up
to 32 approved examples per class from existing examples and datasets; training
examples are allowed, because this is a comparison of execution backends, not
an independent quality evaluation. Missing or sparse examples do not block
technical export. Explicit source multi-task coverage-limit refusals skip the
affected comparisons and require warning acknowledgement; ONNX-only errors
remain fatal. Metrics count only comparable complete examples. Real CPU smoke verifies graph, source SHA, FP32 outputs,
shape (including different batch/sequence lengths), finite scores and classifier adapter. Numerical drift, incomplete
coverage and differences on samples are reported as warnings. An administrator
may explicitly acknowledge warnings and select the technically working
artifact. Unsupported graphs, heads, missing/corrupt artifacts and technical
execution failure are never bypassed. Changes to model rules or thresholds
make the old comparison stale and produce a warning, not a runtime shutdown.
Training and publication are unchanged. Independent quality evaluation remains
a separate task; F1 on automatic samples must not be presented as independent.

Horizon is a shared detector, not a supervised MLModel. Its existing pinned
checkpoint already includes an approximately 1.23 GB FP32 ONNX graph
(onnx/model.onnx); verify all required files against the existing
checkpoint-manifest.json. The graph stays in the read-only local model
directory, never in the 600 MiB ML artifact database. The existing detector
settings provide PyTorch/ONNX FP32 plus validation against the enabled Horizon
rules. The validation report binds the pinned weights, graph, tokenizer and
rule configurations. ONNX uses CPU only. Changed Horizon rules make the comparison report stale; the pinned graph remains technically usable. No examples or enabled rules are required for a real technical CPU smoke. Warnings require administrator acknowledgement when switching. The large models are validated
sequentially to avoid keeping both versions resident.

## Deployment

The ONNX Runtime CPU dependency is already locked in the existing project
closure; the neural lock now includes it. The explicit native Ubuntu neural
seed overlay also pins the ONNX export/checker package and ml-dtypes.
Prepare a compatible, verified **dependency seed** using the approved offline
wheelhouse. Check imports, versions, pip check, actual CPUExecutionProvider,
export and runtime smoke tests. Do not select an application image as seed,
bypass the layer limit or download packages on the isolated Astra host.
The original ONNX feature required a dependency-seed rebuild; this workflow-only revision adds no packages. The source-only builder still rejects changed locks with an old seed. Preserve the existing seed manifest and provenance
mechanism; do not bypass its checks. No change to the training algorithm.

Existing deployment export copies only referenced, validated ONNX archives
from the immutable artifact store, by SHA and size, alongside native model
fixtures. Verify checksums again during restore. The existing Horizon bind
mount is already exported as a local model directory. Older deployments
default to PyTorch and older configuration-only bundles remain readable.

Export/validation are explicit admin jobs, with a separate bounded 7200 s
deadline shared by publisher and durable job ownership; ordinary neural jobs
retain the current timeout. Run export in a maintenance window, particularly
for large models. Two worker processes may duplicate cache memory.

Both CPU inference backends honor the Neural performance thread settings:
MICE_NEURAL_THREADS (intra-op), MICE_NEURAL_INTEROP_THREADS (inter-op).
Zero keeps native PyTorch defaults; ONNX uses conservative defaults 2 and 1.
Set the actual quotas through the existing performance workflow.
For the 8-CPU Astra test host compare 1x4 versus 2x2 at a 4-CPU quota,
inter-op 1, measuring cgroup memory, full mail completion and OCR deferrals.

## Local acceptance

Run the new tiny-model tests, existing Django/host tests, and actual artifact
exports on RuBERT, multi-task RuBERT, SetFit and Horizon. Verify no decision
or evidence changes, including threshold-adjacent samples and long texts.
Test full offline build/update/transfer, revert to PyTorch, missing/corrupt
artifact, legacy saved requests and source/portable Compose. No GitHub Actions
or live deployment until required technical checks pass; comparison warnings remain visible and require explicit acceptance.
