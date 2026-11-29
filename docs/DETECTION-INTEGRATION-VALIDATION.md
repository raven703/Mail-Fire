# Native detection integration — local verification, 2026-11-29

This is a release candidate for second-PC acceptance, not a production deployment.

## Source compatibility

Existing branch: `feature/mice-trainer`, PR #29. Original research HEAD
`d25207d33719ff5a21cee3a87786da35f1eec282` is retained in history.
Merged current `main` `e8c4f67` in commit `aa0d0ae`; merged PR #42 head
`1d1d9ee9f8b6b00e8ae0b178fd15af0cefb19e86` in commit `9656127`.
Both merge-tree checks and merges were conflict-free. Main was fetched again
before publication and is an ancestor of the integration branch, as is PR #42.
No new branch/PR; no change to the unrelated untracked file or checkout in
`/home/user/Mice`. New implementation lives in `/home/user/Mice-Trainer` worktree.

## Executed tests

Using existing server environment `/home/user/.venvs/horizon-integration/bin/python`:

```bash
cd /home/user/Mice-Trainer
/home/user/.venvs/horizon-integration/bin/python -m pytest \
  tests/test_native_detection.py tests/test_ml.py tests/test_trainer_import.py \
  tests/test_multiscale_context.py tests/test_trainer_infrastructure.py \
  tests/test_priority_detection.py -q
DJANGO_SECRET_KEY=local-tests-only /home/user/.venvs/horizon-integration/bin/python manage.py test \
  records.test_detection_settings policy_engine.test_rule_forms pipeline.test_inference \
  pipeline.test_evidence records.test_incident_presentation.GroupedEvidenceTests \
  policy_engine.test_category_catalog.BuiltinContextTests --noinput
```

Results: **134 pytest tests passed; 22 Django SimpleTestCase tests passed**.
Ruff passed for changed/new Python implementation, scripts and tests.
`git diff --check` passed. Django `check` reported no issues.
`makemigrations --check --dry-run`: no changes detected, but history connectivity
check warned about unavailable PostgreSQL (see below).
Templates for settings transfer, ML import, category and rule controls compile.

Coverage includes all context sizes and modes, source offsets and body coverage,
overlap, invalid context/options/NaN, both aggregation functions, threshold boundary
inclusivity, unavailable leader/supporter, raw subthreshold confirmation,
explicit-model vs legacy prediction isolation, inactive model selection without
publication, immutable snapshot subject/hash, missing configured models, removal
of explicit context settings, schema/version/label binding validation, duplicate
JSON rejection, escaped fragment rendering, preserved old ANY/ALL behavior,
trust/checksum/selection/CPU-import boundaries, queueing import without loading
torch in web, existing Trainer/package infrastructure regressions.

## Real model numerical parity

Executed production `app.ml_context.predict` using all four existing B6000 neural
artifacts on RTX 4060 CUDA FP32. Compared to preserved **v3 development-only**
results, not to earlier incomplete attempts. Three first development messages and
the longest development message per model; sizes 128/256/512/768/1024/1536/2048,
whole/windows (50% overlap), subject/no subject, max/top2_mean; paragraph at v3
native control limits (2048 SetFit, 512 RuBERT).

**736 evaluations passed.** Maximum absolute score error:
`6.139278411865234e-06`; tolerance `2e-5`. Batching differs from research, so exact
bitwise float identity is not claimed. No threshold fitting, diagnostic-label
inspection, retraining or weight edits. Initial attempt exposed a real tokenizer
API mismatch (`build_inputs_with_special_tokens` absent in installed Transformers)
and was corrected to v3's audited explicit CLS/SEP layout before final successful
run. The failed initial attempt is not counted as validation.

Reproduction requires original local research **only for developers**, not MICE:

```bash
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/scripts/verify_native_context.py \
  --models /home/user/mice-trainer-data/output/B6000-20261128-five-models \
  --research /home/user/mice-trainer-data/research/multiscale-context/run-20261129-context-v3 \
  --output /tmp/NEW-native-context-parity.json
```

## Runtime-only release package

Repacked from frozen model files without altering their bytes. Native package
inspection verified exactly five artifacts and their SHA-256. Excluded prior
training/split metrics reports and all data, bases and checkpoints. Package size
436,520,339 bytes. `models.zip` SHA-256:
`56e1722b3f9f70e16c7d2e9fab10f5896904aa75e3c761038cd5c4bba25a95e7`.
Settings parser verified 5 model bindings, 2 categories, 68 rules, all disabled.
Settings SHA-256:
`22d8ccbee51ba43f05453b20669a12b95b981f04cf20390e108a328ac294caeb`.
No Horizon or model weights added to Git by this implementation.

## Explicit limitations / work on second PC

An initial wider Django invocation attempted database tests and could not connect
to PostgreSQL at `127.0.0.1:15433`. This is **not a passed test**; no production DB
was substituted. Full database migrations, Docker build, five-model import,
queue/worker integration and browser acceptance remain for second PC, as requested.
No full product build or deployment is claimed on first PC.

Compatibility of immutable native detectors is preserved rather than replacing
their semantics with custom combiners; new OR/AND/priority is for configurable
category rules. The transfer format intentionally does not export integration
credentials, policy changes or reference-document bytes. Reference-based rules
require separately installed matching reference IDs. Missing models cause an
explicit failed import or partial inference, never name-based substitution.

Research quality limits remain: no independent long-mail holdout was added;
Pricing does not meet all three 95% targets; large-context superiority is not
established. Candidate rules and hypotheses remain disabled until administrator
review and second-PC tests. See `docs/DETECTION-HANDOFF.md` for exact procedure.