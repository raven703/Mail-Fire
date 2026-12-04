# Local model training and continuation

The Training tab offers two explicit operations:

- **Обучить новую модель** selects an engine, an optional dataset, and a category
  for binary engines. Neural engines start from the configured local base model.
- **Дообучить существующую** selects a stored model (published or inactive).
  Its engine and category are inherited, not supplied by the browser. The
  original artifact SHA-256 is bound to the queued job and verified by the worker.

Both operations create a **new inactive model**. They never publish, replace,
overwrite, or deactivate the parent. Publication remains an explicit operation
subject to the existing quality gate. Parent ID, name, artifact checksum, data
snapshot, and job ID are recorded in the new model's metrics. No schema migration
is required. Old queued jobs without continuation fields still train new models.

## Data selection

Only analyst-approved examples are used. Without a dataset, all approved
examples are selected. With a dataset, the optional checked-by-default checkbox
also includes approved examples whose dataset is null: message, incident, and
manual examples. Other datasets and unapproved examples are not included.

The current 30–10,000-example limit remains in place. Trainers deduplicate
normalized texts and reject contradictory labels; binary trainers also require
at least six positive and six negative texts, with both classes in every split.
Adding one message is not sufficient to start training. Select the original
reviewed dataset plus added examples to reduce forgetting.

The worker revalidates the data snapshot before training. Changing the selected
examples or removing/changing the parent while a job waits causes an explicit
error rather than silently training a different model.

## Engine behavior

- **RuBERT** loads the parent's local tokenizer and sequence-classification
  weights, including its existing head. Mismatched head sizes are rejected.
- **SetFit** loads the parent's encoder, continues contrastive training, and
  refits its classification head using the selected data (native SetFit behavior).
- **TF-IDF** preserves the fitted vocabulary and IDF values and warm-starts each
  saved logistic classifier. The selected corpus must contain exactly the same
  label set. Train a new model to add labels or rebuild the vocabulary.

Continuation restarts the optimizer/schedule; it is not an interrupted-job
checkpoint resume. No dependency or model download is performed. Neural parent
ZIPs are checked for matching manifest engine/category/format, path traversal,
duplicate entries, entry count, and total extraction size.

## Evaluation limitations

Newly trained models record normalized-text hashes for train/validation/test.
Continuation preserves known assignments and assigns unseen examples to train;
the history is retained across generations. If the selected corpus lacks the
necessary holdout/class coverage, training fails rather than mixing holdouts into
train. Grouped external trainer callers cannot combine group metadata with this
continuation mode.

Legacy/imported models may not include split history. In that case the first
continuation uses the normal split and marks `evaluation_history_known=false`.
That warning remains false through descendants: automatic metrics cannot prove
independence from the parent's historical training data. The UI warns before
training and in the result's metrics. Evaluate against an independent held-out
dataset before publishing. Metrics do not guarantee retention of old abilities.

## Local verification and deployment

`records.test_model_finetuning` covers permissions, form validation, dataset and
added-example selection, parent/data mutation rejection, status rendering, and
inactive-version creation without altering the published model. Real TF-IDF,
RuBERT, and SetFit tests run offline with synthetic tiny models in the local
neural image against isolated PostgreSQL; optional dependency tests skip on web.

Affected services: `web` (forms/templates), `ml` (TF-IDF worker), `neural` (neural
worker), and `frontend` (training-dialog JavaScript). Build application images
using `Dockerfile.application` and their existing local dependency-specific seeds;
build frontend using `Dockerfile.frontend-offline`. Preserve deployment `.env`,
volumes, limits, and all unrelated service definitions. No migration or automatic
production training is needed.

The shared ML header now reports the actual inference configuration and published
model count on every ML page. Configuration status is not a worker health check.