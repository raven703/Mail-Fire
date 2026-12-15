# ONNX Runtime FP32 inference

The architecture of a model (RuBERT, RuBERT Multitask, SetFit) and its training
artifact remain unchanged. PyTorch is the default for all existing model rows.
The model metrics page adds only the inference backend selector and an explicit
export/validation action. The selected graph is separate, content-addressed,
bound to the source SHA-256, cached per worker, and never substituted for the
source SHA used by existing rules. No FP16, INT8 or implicit fallback.

The export job runs only on the neural worker. Choose a reviewed independent
dataset containing at least six positive and six negative examples; up to 32
per class are selected deterministically after excluding known train/validation
hashes. The gate checks finite score drift (1e-4 maximum), identical decisions
under current model/rule cutoffs and context configurations, complete coverage,
fragment/span identity, and model F1/precision/recall. This bounded gate is not
a substitute for a full independent quality benchmark. Unknown training history
must be considered when choosing the dataset. Unsupported graphs, heads,
missing artifacts, failed export or validation explicitly fail; do not activate
ONNX until quality equivalence has been verified. New rule/threshold changes
should be revalidated. Native training and model publication are not changed.

Horizon is a shared detector, not a supervised MLModel. Its existing pinned
checkpoint already includes an approximately 1.23 GB FP32 ONNX graph
(onnx/model.onnx); verify all required files against the existing
checkpoint-manifest.json. The graph stays in the read-only local model
directory, never in the 600 MiB ML artifact database. The existing detector
settings provide PyTorch/ONNX FP32 plus validation against the enabled Horizon
rules. The validation report binds the pinned weights, graph, tokenizer and
rule configurations. ONNX uses CPU only. Changed Horizon rules require a new
validation or an explicit return to PyTorch. The large models are validated
sequentially to avoid keeping both versions resident.

## Deployment

The ONNX Runtime CPU dependency is already locked in the existing project
closure; the neural lock now includes it. The explicit native Ubuntu neural
seed overlay also pins the ONNX export/checker package and ml-dtypes.
Prepare a compatible, verified **dependency seed** using the approved offline
wheelhouse. Check imports, versions, pip check, actual CPUExecutionProvider,
export and runtime smoke tests. Do not select an application image as seed,
bypass the layer limit or download packages on the isolated Astra host.
A dependency-seed rebuild is required: the source-only builder rejects changed
locks with an old seed. Preserve the existing seed manifest and provenance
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
or live deployment until tests and quality comparisons are successful.
