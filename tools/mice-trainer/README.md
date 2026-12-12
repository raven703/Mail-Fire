# Multi-task RuBERT (development only)

`trainer.py multitask` uses one shared RuBERT-tiny2 encoder, a SAFE/THREAT
sequence head and an O/B-THREAT/I-THREAT token head. It does not modify the
production runtime. Its explicitly typed `rubert-multitask` ZIP is **not** a
drop-in production RuBERT artifact. Both heads and the tokenizer/config are
saved; use `multitask predict` to reload them without remote code.

`train` and `smoke` also create `models.zip`: the standard MICE import package
with `manifest.json`, `report.json` and the unchanged nested model artifact.
MICE 2026.12.12.1 supports this engine through its web import; imports remain
inactive, `development_only=true` and `eligible=false`, not production-approved.
To package an earlier training run without loading weights or retraining:

```bash
python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py multitask export \
  --model /home/user/mice-trainer-data/runs/C2-multitask-gemini-20261212 \
  --output /home/user/mice-trainer-data/runs/C2-multitask-gemini-20261212/models.zip
```

Export checks the original artifact SHA-256, category, threshold and development
restrictions, retains recorded library versions and metrics, and refuses to
overwrite an existing output. It does not evaluate validation or test data.

Input must have explicit locked train/validation/test splits and the normal
Trainer id/group_id/text/labels fields. `threat_spans` is a sorted list of
nonoverlapping `{start, end}` objects in original Python Unicode character
coordinates, start inclusive/end exclusive. Text is never stripped. The fast
BERT tokenizer maps intersecting subwords to BIO; cuts inside a subword expand
to that token. Unalignable spans or distinct spans sharing a subword fail.

`span_annotation_status` semantics:

- `complete`: all ordinary tokens supervised, outside spans is O.
- `partial`: only annotated span tokens supervised; other tokens are -100.
- `unannotated` or missing: sequence loss only, even if spans are present.

Special/padding tokens are always ignored. Token loss uses each original token
once (first overlapping window occurrence); inference averages token logits
over its contexts and decodes BIO globally. Sequence loss uses the existing
message-level max-margin aggregation, not positive labels on every window.
Joint loss is `sequence_loss_weight * sequence_CE + token_loss_weight * token_CE`;
both weights must be positive. Empty token supervision produces finite zero
token loss. Oversampling is at message level, train only. Early stopping selects
validation sequence AP; the final sequence threshold is reselected for target
recall. Test is never scored by this development-only command.

Default profile: `profiles/multitask.yaml`, windows 512/128, oversampling,
seed 42, patience 2, CUDA with no CPU fallback. All base weights must already
exist locally; no downloads. `--device cpu` is an explicit opt-in.

```bash
python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py multitask validate \
  --dataset ~/mice-trainer-data/datasets/mice_threat_multitask_real_v1.jsonl
python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py multitask smoke \
  --dataset ~/mice-trainer-data/datasets/mice_threat_multitask_gemini_v1.jsonl \
  --output ~/mice-trainer-data/runs/multitask-smoke --device cuda
python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py multitask predict \
  --model ~/mice-trainer-data/runs/multitask-smoke --text 'Текст для проверки'
```

`smoke` selects a small train/validation subset (both sequence classes,
available annotation statuses and a long train message), performs exactly two
optimizer steps, then verifies export plumbing. Its quality metrics have no
statistical meaning. `train` is a separate explicit command, not run by smoke;
it accepts `--profile`, `--max-steps` and the same dataset/base/output options.

Outputs: model.zip, training.json, profile.json, split.json, validation predictions,
FP/FN and validation-spans.jsonl with original character offsets and text.
Token precision/recall/F1 and token-aligned exact-span metrics use **complete
messages only**. Partial annotations report known-token BIO accuracy and
annotated-positive token recall separately; precision/F1 are null, not inferred
from unknown tokens. Missing coverage reports null, never perfect scores.
Extracted spans are model proposals, including on SAFE predictions, not proof
of a threat. Full training is required before quality comparisons.

# TF-IDF development-only

Штатный TF-IDF — словесные n-граммы (1, 2), до 50000 признаков,
OneVsRest LogisticRegression; символьные n-граммы используются только аудитом
похожести датасета, не классификатором. В development-only разрешена одна
категория через `--categories`; `--target-recall 0.95` выбирает порог на validation.
Test не оценивается, eligibility всегда false. Модель сохраняется как `model.pkl`,
метрики — `training.json`, предсказания/FP/FN — JSONL (для нескольких категорий
в подпапках `category-<sha256 категории>`). Стандартный режим без этих опций
сохраняет прежние требования к категориям и выбор порога по F1.

# SetFit: оконное обучение на уровне писем

Профиль `profiles/setfit-windows.yaml`: окна 512 токенов, перекрытие 128,
начальный batch size 4, одна полная контрастивная эпоха (5 итераций пар).
`--max-steps -1` (по умолчанию) не ограничивает число шагов; `--epochs`
и `--max-steps` задаются явно. Доступны `--max-length`, `--window-overlap`,
`--target-recall` и JSON/YAML-профили. Для профилей нужен явный `--device cuda`.

SetFit сохраняет двухэтапную схему: контрастивное обучение SentenceTransformer
на парах **писем**, затем LogisticRegression на эмбеддингах писем. Все окна
участвуют в среднем эмбеддинге письма; положительная метка не размножается
на окна. Порции окон ограничены batch size, активации пересчитываются при
backpropagation. При CUDA OOM весь запуск повторяется с исходных весов,
тем же seed, новым optimizer и вдвое меньшим batch size, вплоть до 1;
после этого OOM считается ошибкой. Перехода на CPU нет.

`--development-only` обучает только на train, выбирает лучший checkpoint
по message-level validation AP и порог по validation target recall, сохраняет
`validation-predictions.jsonl`, FP/FN и запрещает eligibility. Test не оценивается.
Сохраняются фактический batch size, повторы OOM, число optimizer steps,
время и пики allocated/reserved CUDA VRAM, параметры обработки в config,
manifest и training metadata. Числа VRAM — счётчики PyTorch, не общий расход GPU.
Для production нужен совместимый runtime с `mean_embedding`; старый SetFit
runtime, вызывающий напрямую `predict_proba(texts)`, для этих артефактов непригоден.

# Context and multiscale research (offline, no training)

Run from the existing Trainer checkout/environment. Four trusted local B6000
artifacts are loaded without changing weights. Output must not already exist.

```bash
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py multiscale \
  --device cuda --output /home/user/mice-trainer-data/research/multiscale-context/my-new-run
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/multiscale_verify.py \
  --output /home/user/mice-trainer-data/research/multiscale-context/my-new-run
```

Defaults point to the existing B6000 model folders, B-500-New development and
B1000-A-100 diagnostic inputs. Override with `--models`, `--development`,
`--diagnostic`, and `--previous` as needed. Inputs are hashed and read only.
All four development runs finish and all configurations/ECDF transforms are
locked before diagnostic inference starts. Diagnostic scores never tune settings.
No equal voting or training is performed. A new independent corpus still requires
a separately locked evaluation; the diagnostic corpus is not a blind holdout.

Contexts 128/256/512/768/1024/1536/2048 include specials and optional subject.
Token-ID windows cover the body with 50% payload overlap. Transformer word
embedding hooks verify actual nonpadding IDs, including 2048-token and changed-tail
probes, and native/explicit scoring parity. The preserved SetFit pooling,
normalization and classifier head are used. RuBERT bypasses the native helper's
hard-coded 512-token truncation only in this research module, not in MICE runtime.
Same-model cross-scale priority is not independent-family corroboration.

Required outputs include `REPORT.md`, `ALL-CONFIGURATIONS.md`, `summary.json`,
`detection-config.json`, `predictions-all.jsonl`, `errors.jsonl`, model/input audits
and `SHA256SUMS.json`. The verifier independently recomputes every confusion matrix,
compares earlier frozen candidates, reports length coverage and best fixed context.
These configurations are research artifacts, not a native import package.

# MICE Trainer (experimental)

## Реальные EML: предварительная разметка и внешний анализ без обучения

### Смешанный импорт EML/MSG и вложенные письма

Массовый импорт продолжает работу после ошибки отдельного файла. `parse_status`
имеет значения `ok`, `partial`, `failed` (failed записывается в реестр без пустой
обучающей строки). Дефекты MIME, включая отсутствующую закрывающую границу,
фиксируются, доступные тело и вложенные письма сохраняются. Ошибка дочернего
письма не отменяет доступные тексты остальных сообщений дерева. Весь затронутый
источник помечается partial; такие записи блокируются для обучения/разделения/CV,
даже после применения меток, до отдельной ручной проверки качества парсинга.

`--error-registry /absolute/path/issues.jsonl` задаёт локальный реестр исходных
файлов, статусов, позиций вложений и причин; по умолчанию он создаётся рядом с
выходом как `OUTPUT.errors.jsonl`. Реестр не передавать наружу. Общий бюджет
настраивается `--max-total-bytes` (например, `1073741824` для 1 GiB); превышение
не скрывается: оставшиеся источники учитываются как failed. Лимиты на отдельное
письмо и вложенность сохраняются. Каждые 100 файлов выводится прогресс.
Файлы разбираются последовательно, ссылки на MIME/MSG-объекты освобождаются;
в памяти остаются уникальные тексты и индекс глобальной дедупликации.
Итог включает `input_total`, `source_status`, `balance_ok`: сумма ok/partial/failed
обязана совпадать с числом входных файлов. При наличии доступных записей импорт
завершается успешно с явной статистикой проблем; при отсутствии текстов — ошибкой.
В режиме `--review-folders` каталог `analysis` никогда не является входом:
исходники должны находиться в positive/hard_negative/negative/unknown.

Для подготовки только датасетов (без PyTorch, моделей и серверных зависимостей):

```bash
bash /home/user/Mice-Trainer/tools/mice-trainer/install.sh --dataset-only
```

Используется `extract-msg==0.58.2`, как в `requirements.parser.lock` MICE.
Лёгкие зависимости перечислены в
`/home/user/Mice-Trainer/tools/mice-trainer/requirements-dataset.txt`.
Установку здесь не запускали; она не нужна для проверок через Actions.

В четыре каталога ниже можно одновременно помещать EML и Outlook MSG.
`--format auto` (теперь значение по умолчанию) определяет формат по расширению
без учёта регистра. Старые `--format eml` и `--format msg` также включают смешанный
mail-only импорт каталога; `--format csv/jsonl` сохраняют прежний смысл.

```bash
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py dataset import \
  --format auto --review-folders \
  --input /home/user/mice-trainer-data/eml-review \
  --output /home/user/mice-trainer-data/eml-review/prepared/mail-v2.jsonl \
  --max-depth 5 --max-messages 100 \
  --max-file-bytes 20971520 --max-extracted-bytes 52428800 \
  --max-total-bytes 268435456
```

Лимиты: глубина от корня (корень — 0), до 100 сообщений **включая корень на один
исходный файл**, до 20 MiB исходного/вложенного mail-файла, до 50 MiB извлечённых
данных на исходный файл и 256 MiB на весь импорт. Учёт объёма консервативный:
считает разобранные mail-байты и извлечённый текст, а не только итоговый JSONL.
Дополнительно ограничено количество MIME-частей/Outlook-вложений.
Пределы проверяются на границах вызовов парсеров; это не OS sandbox и не жёсткий
лимит памяти стороннего декодера. Для недоверенной почты используйте отдельный
ограниченный процесс/учётную запись. Никаких внешних программ парсер не запускает.

Рекурсивно поддержаны EML→EML, EML→MSG, MSG→EML, MSG→MSG, MIME `message/rfc822`
(включая base64/quoted-printable) и встроенные Outlook Message objects.
Текст каждого сообщения — **только его собственные тема и тело**, plain предпочтительнее
HTML; HTML преобразуется в текст без script/style. Цитаты внутри самого тела не
распознаются как отдельное письмо. PDF, Office, изображения, архивы и OCR не обрабатываются.

Каждое сообщение хранится отдельной строкой. SHA-256 нормализованного текста задаёт
`id`; `sources` содержит путь/хеш оригинального EML или MSG, формат, глубину,
`root_id`, `parent_id`, путь позиции `location` внутри дерева и `text_origin`.
При дедупликации одинаковые сообщения объединяются с сохранением всех вхождений.
Дерево восстанавливается по `(исходный файл, location)` и `parent_id`.
Собственные тексты не склеиваются с вложенными. Дочерние сообщения всегда `pending`
с пустыми labels, даже если при старом импорте родителю явно задан `--label`/`--negative`.
Предварительная метка каталога у дочернего сообщения — лишь происхождение, не его класс.

Все сообщения дерева связываются в одну группу; общий вложенный текст дополнительно
объединяет группы разных корней, в том числе при `dataset merge`. Разделять следует
**после объединения полного корпуса и ручной разметки**, существующими командами
Trainer: нельзя независимо импортировать/делить будущие train и test.
Противоречащие окончательные метки/разбиения одинакового текста приводят к ошибке,
не к скрытой перезаписи или переносу записей между выборками.

Разбор прекращается при первой ошибке/превышении лимита, возвращает ненулевой код
и краткий JSON со статистикой `formats`, `nested_messages`, `errors` и причиной.
Успешная статистика считает все вхождения до дедупликации. Выходной датасет создаётся
только после успешного разбора всех источников. Пустые/некорректные сообщения не
пропускаются молча. Оригиналы не изменяются.

Существующий `dataset export --anonymize` сохраняет очищенные тему/тело каждого письма
и безопасные структурные связи `message_structure`, но не пути/хеши исходников.
Ручная проверка перед внешней передачей по-прежнему обязательна.

Исходные файлы разместить в `/home/user/mice-trainer-data/eml-review/`:
`positive/` (подтверждённые положительные), `hard_negative/` (предположительно
сложные отрицательные), `negative/` (предположительно обычные), `unknown/`
(неразмеченные). Подкаталоги допустимы, расширения `.eml` и `.EML` поддержаны.
Не использовать символические ссылки. Оригиналы только читаются.

Из корня `/home/user/Mice-Trainer`, используя существующее Python-окружение
Trainer с лёгкими зависимостями (numpy/scikit-learn/PyYAML):

```bash
cd /home/user/Mice-Trainer
umask 077
python tools/mice-trainer/trainer.py dataset import --format eml --review-folders \
  --input /home/user/mice-trainer-data/eml-review \
  --output /home/user/mice-trainer-data/eml-review/prepared/import-v1.jsonl
python tools/mice-trainer/trainer.py dataset inspect \
  --input /home/user/mice-trainer-data/eml-review/prepared/import-v1.jsonl
```

Локальный JSONL содержит тему, декодированный plain/HTML-текст (без вложений),
стабильный ID по нормализованному тексту, группу переписки и `sources`:
абсолютный путь, SHA-256 исходного EML, исходную предварительную метку каталога.
Одинаковые тексты объединяются, но **все источники и их предварительные метки
сохраняются**. Изменение текста меняет ID; ID не является хешем самого EML.
Заголовки From/To и Message-ID не экспортируются как поля; адреса в теле могут оставаться.
Даже `positive` не превращается автоматически в категорию: у всех записей
`annotation_status: pending`, `labels: []` — здесь это ещё не отрицательная разметка.
Обучение, разделение и эксперименты с pending-записями блокируются.

Перед экспортом создать **вне Git** файл
`/home/user/mice-trainer-data/eml-review/analysis/redactions.json` — JSON-массив
чувствительных строк: ФИО, названий организаций, адресов, проектов, реквизитов и т. п.
Пример структуры: `["Имя Фамилия", "Название организации"]`.
Пустой массив допустим, но не заменяет проверку содержания.

```bash
python tools/mice-trainer/trainer.py dataset export --format jsonl --anonymize \
  --input /home/user/mice-trainer-data/eml-review/prepared/import-v1.jsonl \
  --redactions /home/user/mice-trainer-data/eml-review/analysis/redactions.json \
  --output /home/user/mice-trainer-data/eml-review/analysis/analysis-v1.jsonl
```

Внешний JSONL содержит только `id`, очищенные `subject`/`body`,
`preliminary_labels` и `annotation_status`. Локальные пути, хеши EML и group_id
исключаются. Удаляются заданные строки (без учёта регистра), типовые email,
HTTP(S)-ссылки и длинные номера. **Это кандидат для ручной проверки, а не гарантия
анонимности**: ФИО, подписи, короткие номера, нестандартные контакты и коммерческие
секреты могут остаться. Перед внешней передачей проверить весь файл и дополнить
список очистки; не отправлять локальный `import-v1.jsonl` или redactions.json.
Сам Trainer ничего никуда не отправляет, модели и LLM не подключает.

После анализа человек проверяет уточнённые метки и сохраняет локальный JSONL:
`{"id":"ID_ИЗ_ЭКСПОРТА","labels":["CATEGORY_ID"]}` — один объект на строку.
`labels: []` означает **явно подтверждённый** отрицательный пример; пропущенный ID
остаётся pending. Категории задаёт пользователь, не программа.

```bash
python tools/mice-trainer/trainer.py dataset apply-labels \
  --input /home/user/mice-trainer-data/eml-review/prepared/import-v1.jsonl \
  --annotations /home/user/mice-trainer-data/eml-review/analysis/reviewed-labels-v1.jsonl \
  --output /home/user/mice-trainer-data/eml-review/prepared/reviewed-v1.jsonl
```

Применение проверяет уникальность и существование ID, сохраняет источники,
предварительные метки и исходный текст. Оно не запускает обучение и не изменяет EML.
Все выходные файлы должны быть новыми: для повторного прохода использовать `v2`.
Каталоги, реальные письма, аннотации и результаты не добавлять в Git.

## Training jobs and deployment packages

Infrastructure-only verification does **not** require training, GPU checks,
base-model downloads, dataset generation or quality evaluation. The historical
smoke commands below are not part of infrastructure verification.

Copy `tools/mice-trainer/job.example.json` to the GPU computer and edit it.
Paths are resolved relative to the job JSON (home `~` is supported).
`evaluation_dataset` is optional and may be omitted or null. `base` is optional;
the default is `~/mice-trainer-data/base_models/rubert-tiny2`. Base weights must
already exist locally; run-job never downloads them. Output must not exist.
Engine names are `tfidf`, `setfit`, `rubert`; device is `auto`, `cpu`, `cuda`.
Epochs and batch_size are positive integers; max_steps is a positive integer
or -1 for training by the specified epoch count. Seed is nonnegative,
min_f1 is in [0, 1]. These job fields are required, even for TF-IDF (whose
native algorithm does not use neural training parameters).

```bash
python tools/mice-trainer/trainer.py run-job /path/to/job.json --dry-run
# Later, separately on the RTX 4060 host, after reviewing the plan:
python tools/mice-trainer/trainer.py run-job /path/to/job.json
```

Dry-run reads and validates the job and dataset, verifies class coverage and
grouped train/validation/test assignments, and prints the model count without
creating outputs, loading neural models, training or inference. CUDA availability
and local base-model usability are checked only when native training is invoked.
TF-IDF needs at least two categories and exports one global multilabel model;
each neural engine exports one binary model per selected category. For two
categories and all three engines the plan contains five models. Dataset size
is limited to 30–10000 examples in this workflow. User category IDs must already
exist in MICE before import; arbitrary category counts retain native engine
constraints and available-memory limits.

Every engine receives the same persisted group split. Native trainers select
thresholds on validation and calculate validation/test metrics and quality gates.
The optional independent dataset must not overlap by ID, group or normalized
text, must cover positive/negative examples, and is evaluated after training
without recalibrating thresholds. A failed quality gate does not silently drop
a model: its status is preserved for review and native manual activation rules.

Results contain plan.json, split.json (no mail text), per-model native exports,
per-model Python stdout/stderr logs, report.json and models.zip. Native-extension
output is not guaranteed to enter the Python log; capture the entire CLI output
externally if needed. The temporary input copy is removed on success or exception
(an abrupt OS/process termination may leave it; protect the output directory).
Failures produce a failed report and no deployable completed package; use a new
output directory for a retry. No resume or parallel training is implemented.

The ZIP format version 1 contains only manifest.json, report.json and explicitly
listed final model.pkl/model.zip artifacts. Manifest records category IDs,
engines, thresholds, metrics, eligibility, library versions and SHA-256 hashes
for artifacts and report. No emails, base snapshots or intermediate checkpoints
are packaged. Neural native archives necessarily contain their final trained
weights; no separate base-model directory is included. SHA-256 detects corruption,
not authenticity; there are no signatures or certificates.

### Web import (administrator only)

1. Open **ML-модели и обучение → Импорт обученных моделей**.
2. Select models.zip and click **Просмотреть пакет**. This only inspects metadata
   and hashes, checks categories/library compatibility and ZIP limits; it does not
   deserialize models.
3. Review categories, engines, thresholds, quality gates and metrics. Select models
   or the entire package. Re-select the **same ZIP** (browsers cannot retain file
   inputs after preview); its digest must match the session's preview digest.
4. Explicitly confirm trust in the source and import. Trusted native artifacts may
   execute pickle/checkpoint code: do not import untrusted packages even if hashes
   match. CPU inference validates selected artifacts, not classification quality.
5. Imported MLModel rows are **inactive**. Use the existing manual activation
   controls later. Import never trains models or changes existing active models.

CLI uses the same service and retains legacy folder imports:

```bash
python manage.py import_trainer_model /trusted/models.zip --trust-local-artifact
python manage.py import_trainer_model /trusted/models.zip --trust-local-artifact --commit
# Optional repeated --model m1 --model m2 selects manifest model IDs.
```

Exact runtime versions of numpy/scikit-learn are required; neural models also
require torch/transformers/safetensors, and SetFit additionally setfit and
sentence-transformers. For torch only, official wheel flavor suffixes `+cpu`
and `+cu<digits>` (for example `+cu132`) are ignored: the complete public
version must still match, including prerelease/dev markers. Other local torch
suffixes and all other critical dependency versions remain strictly checked.
CPU inference validation after explicit trust confirmation is still required.
This conservative policy may require matching server
dependency locks. ZIP limits: 1000 outer entries, 512 MiB per file, 2 GiB expanded
total, 4 MiB manifest/report; native neural ZIPs allow at most 300 entries.
Reverse-proxy/upload limits may be lower. All entries are validated, including
unselected models. No ZIP extraction is performed by package inspection.

Infrastructure tests (isolated environment; no real training):

```bash
python -m pytest tests/test_trainer_infrastructure.py tests/test_trainer_import.py -q
```

Do not run the whole historical Trainer test suite for an infrastructure-only
check: some legacy tests deliberately train TF-IDF or generate smoke datasets.

Run from the repository root in an isolated Python environment. No Django,
PostgreSQL, Celery, RabbitMQ or Docker services are required.

The CLI calls app.ml, app.ml_split, app.ml_engines and app.ml_runtime directly.
Server training continues to default to CPU. No changes to the runtime selection
policy or model serialization formats.

## Environment

Install the native ML dependencies in a dedicated environment, using the
appropriate PyTorch distribution for the training GPU. Record the actual versions
and compare them with the server environment before deploying artifacts. In
particular, scikit-learn pickle compatibility across versions is not guaranteed.

## First smoke test

```bash
source ~/.venvs/mice-trainer/bin/activate
cd /home/user/Mice-Trainer
python tools/mice-trainer/trainer.py download-base
python tools/mice-trainer/trainer.py smoke-data --output ~/mice-trainer-data/datasets/smoke.jsonl
python tools/mice-trainer/trainer.py train --engine tfidf --dataset ~/mice-trainer-data/datasets/smoke.jsonl --output ~/mice-trainer-data/output/smoke-tfidf
python tools/mice-trainer/trainer.py train --engine rubert --category pack-ru2-financial-plans --device cuda --max-steps 3 --dataset ~/mice-trainer-data/datasets/smoke.jsonl --output ~/mice-trainer-data/output/smoke-rubert
python tools/mice-trainer/trainer.py train --engine setfit --category pack-ru2-financial-plans --device cuda --max-steps 3 --dataset ~/mice-trainer-data/datasets/smoke.jsonl --output ~/mice-trainer-data/output/smoke-setfit
CUDA_VISIBLE_DEVICES="" python tools/mice-trainer/trainer.py predict --model ~/mice-trainer-data/output/smoke-rubert --text "Закрытый бюджет будущего года"
CUDA_VISIBLE_DEVICES="" python tools/mice-trainer/trainer.py predict --model ~/mice-trainer-data/output/smoke-setfit --text "Закрытый бюджет будущего года"
```

The smoke fixture is intentionally simplistic and is not suitable for measuring
real-world accuracy. Use unique output directories for each run. A failed
training run may leave an incomplete output directory; do not deploy it.

## Dataset and training

JSONL rows require id, group_id, labels, and either text or subject plus body.
Only the text is passed to the classifier. Category IDs are arbitrary nonempty
strings. The first smoke fixture uses pack-ru2-financial-plans and pack-ru2-pricing.
Exact normalized duplicates are rejected. Optional preassigned split metadata
must be consistent across groups. Otherwise the native deterministic 60/20/20
split is used and class coverage is checked. Split assignments are exported.
Near-duplicate and semantic-group audits are required upstream.

TF-IDF produces one global model. Each neural engine produces one binary model
per category. Use explicit --epochs and --max-steps for full training after
the GPU smoke test. Default step limits preserve native behavior (120/150).
Use --max-steps -1 to request epoch-based training, subject to the installed
training-library version supporting that value.

Base weights are downloaded only by the explicit download-base command.
It resolves and records the model revision; subsequent training uses local
files. The model source is cointegrated/rubert-tiny2, as in native MICE.

Output directory: native model.pkl or model.zip, training.json (thresholds,
metrics, quality gate, hash, package versions), split.json. Keep these together.
predict and evaluate reload native artifacts using CPU runtime. Evaluate on an
independent JSONL corpus; exact text and scenario group overlap is rejected,
but near-duplicate detection still requires external corpus auditing.
Never adjust thresholds against the final independent evaluation set.

Only load artifacts created in a trusted environment. A hash is not an
authenticity guarantee. Native artifacts can contain executable pickle data.
The explicit server import command below creates inactive models only.
Do not copy model files directly into the production DB.

## Automatic installation and diagnostics

```bash
bash /home/user/Mice-Trainer/tools/mice-trainer/install.sh
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py doctor --require-cuda
```

Replace `/home/user/Mice` with your absolute checkout path. Requires Linux/WSL2,
Python 3.12+ with venv and internet access to PyPI. No apt, sudo, server, Docker
or driver installation. On WSL install the NVIDIA driver on Windows only.
The installer uses native `requirements.training.lock`, `requirements.neural.lock`
and `tools/mice-trainer/requirements-dev.lock`, runs pip check and real CUDA
matrix multiplication when a GPU is available. Set `MICE_TRAINER_ENV` or `PYTHON`
to override the environment/interpreter. All four data directories are created:
`/home/user/mice-trainer-data/{datasets,base_models,output,logs}`.

For repeatable base downloads use
`--revision e8ed3b0c8bbf4fb6984c3de043bf7d2f4e5969ae`. Training/inference are offline.
`doctor` writes `/home/user/mice-trainer-data/logs/doctor.json`.
Training automatically tees stdout/stderr and library progress into timestamped
files in `/home/user/mice-trainer-data/logs/`.

## Arbitrary categories, devices and seed

`--category ID` selects one neural binary model; run once per category.
TF-IDF uses all corpus labels or a subset selected with `--categories ID1 ID2 ...`
(at least two labels, as required by the native global classifier).
Neural models together implement multilabel classification exactly as in MICE.
Unlisted labels on a row mean negative examples: annotations must be complete.
`labels: []` is supported. No fixed category catalog is required in the Trainer.

`--device auto` (CLI default) selects CUDA if available, otherwise CPU.
`cuda` fails explicitly if unavailable; `cpu` forces CPU including SetFit's
underlying Trainer. Native server training still defaults to CPU.
TF-IDF always uses CPU regardless of this argument.
`--seed 42` controls grouped splitting and training. Existing explicit split
assignments are preserved. Grouped 60/20/20 proportions apply to group counts,
not necessarily row counts. There is no automatic search for a favorable seed.

Example full epoch-based training (positive max-steps overrides epochs):

```bash
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py train \
  --engine setfit --category pack-ru2-pricing --device auto \
  --batch-size 8 --epochs 2 --max-steps -1 --seed 42 \
  --dataset /home/user/mice-trainer-data/datasets/B-6000.jsonl \
  --output /home/user/mice-trainer-data/output/B6000-setfit-pricing
```

For RuBERT change `--engine rubert` and use a new output directory.
Reduce batch size on CUDA OOM. RuBERT truncates at 512 tokens.
`--min-f1` controls the eligibility gate, never publication.

**Semantic leakage:** the dataset author must assign the same `group_id` to
every variant of a scenario/template/thread. Automatic semantic clustering or
near-duplicate detection is not performed. Different hashes do not prove semantic
independence. B-1000 must be independently authored and grouped, not a renamed
copy of training examples. Evaluation rejects text/group overlap with all three
training partitions and never adjusts thresholds.

## Real end-to-end verification

```bash
/home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/smoke_check.py
/home/user/.venvs/mice-trainer/bin/python -m pytest \
  /home/user/Mice-Trainer/tests/test_ml.py /home/user/Mice-Trainer/tests/test_ml_datasets.py \
  /home/user/Mice-Trainer/tests/test_mice_trainer.py /home/user/Mice-Trainer/tests/test_trainer_import.py -q
CUDA_VISIBLE_DEVICES='' /home/user/.venvs/mice-trainer/bin/python /home/user/Mice-Trainer/tools/mice-trainer/trainer.py evaluate \
  --model /home/user/mice-trainer-data/output/B6000-setfit-pricing \
  --dataset /home/user/mice-trainer-data/datasets/B-1000.jsonl \
  --output /home/user/mice-trainer-data/output/B6000-setfit-pricing/B1000.json
```

The smoke suite trains five native models (global TF-IDF and both initial
categories for each neural engine), reloads them on CPU, evaluates a separate
plumbing fixture, repeats training and compares metrics, splits and CPU scores.
All artifacts/logs remain outside Git. See `TEST_RESULTS.md` for actual results.
The fixture is not a realistic semantic benchmark; B-6000/B-1000 quality remains
to be measured. A seed is not a cross-hardware or cross-version bitwise guarantee.

## Trusted transfer to the existing MICE server

1. Transfer the complete export directory via a trusted channel. Compare hashes
   with a manifest received separately. Hashes alone do not prove authenticity.
2. Align server dependency versions with native locks, especially scikit-learn.
3. Deploy this branch's import command to the existing server. Do not install the
   server on the training computer. Ensure referenced category IDs already exist.
4. Run the following **on the server**, initially without `--commit`:

```bash
CUDA_VISIBLE_DEVICES='' python /srv/mice/manage.py import_trainer_model \
  /srv/mice-import/B6000-setfit-pricing --trust-local-artifact
```

After backup and administrator approval, add `--commit --name B6000-setfit-pricing`.
Paths above are deployment examples; replace with your server's absolute paths.
Dry run verifies SHA-256, scikit-learn version, native CPU inference and category
existence. Commit creates a new `MLModel(active=False)` and does not update any
existing model/category or activate the import. Repeat import creates another row.
Quality-gate eligibility is retained; publication stays a separate manual native
operation. The management command needs Django/DB **only on the existing server**.
It was not executed against the working database during development.

Never import untrusted pickle/joblib/checkpoints: they can execute code.
There is intentionally no public upload endpoint or automatic publication.


## Priority detection research (replaces equal voting)

Use the new offline module on cached scores, not the old local K-of-N search.
It is intentionally separate from model training and the production runtime.
One leading feature per category, one optional corroborating feature from a
different detector family. A leading score at or above the upper threshold is
accepted independently; between thresholds it requires corroboration; below
the lower threshold it is rejected. A supporter alone cannot trigger a
category. A standalone baseline is always evaluated, and is selected instead
if no priority configuration improves its development ranking.

Input JSONL: one row per letter with id, group_id, labels, text (or subject
and body), and numeric score maps. The supplied priority-spec.example.json
uses the B1000 evaluation cache layout: financial_scores for Financial and
scores for Pricing. Adapt the B500 iteration-2 cached scores to this layout
by ID join, preserving exact feature definitions and labels. Do not use
predicted labels as scores. Missing features, non-finite scores, duplicate
texts or IDs are errors, never implicit negatives. The adapter for local
B500 artifacts is not included because those files are not tracked in Git.

Calibrate exclusively on B-500-New development scores. The inspected
B1000-A-100 is diagnostic only; do not tune on it or call it final holdout.
Review candidate feature lists before calibration; they are illustrative,
not proven winners. Keep model/checkpoint, rule-set, hypothesis, tokenization
and fragment aggregation provenance identical across score caches.
Supply explicit thresholds per candidate feature if desired; otherwise
the default 21-point score quantile grid is deterministic. Thresholds are
raw score cutoffs, NOT probability percentages. The high branch needs
empirical precision >= 0.95 and at least 10 predictions by default; this
is a development filter, not a statistical guarantee. The grid is a
bounded search, not proof of global optimum. Choose no further feature or
threshold variants after observing the new independent test.

    python tools/mice-trainer/priority_detection.py calibrate --scores /path/to/B500-scores.jsonl --spec tools/mice-trainer/priority-spec.example.json --output /path/to/priority-dev
    python tools/mice-trainer/priority_detection.py evaluate --scores /path/to/new-independent-scores.jsonl --config /path/to/priority-dev/detection-config.json --output /path/to/priority-holdout

The calibration output contains detection-config.json and report.json
with best standalone, priority, max recall under target precision,
high-branch and corroboration metrics. Locked evaluation compares selected,
standalone and best priority configurations, preserves per-letter decisions
and reasons, reports category metrics, joint detection and exact target
label sets. It rejects ID/group/normalized-text overlap with calibration,
but cannot establish semantic independence or prevent tuning by the caller.
Report high-branch quality separately on new data. No model or corpus is
modified. The exported configuration is research-only, not an importable
MICE policy. Production integration is a later task.

    python -m pytest tests/test_priority_detection.py -q

## Research and product assembly

See [PRIORITY-WORKFLOW.md](PRIORITY-WORKFLOW.md). Research stays on the training PC; only approved runtime artifacts move to the assembly PC.

## Opt-in RuBERT training profiles (trainer branch)

Use the existing train command with --profile tools/mice-trainer/profiles/small-dataset.yaml.
Without a profile the previous behavior is preserved. JSON job files can optionally include
"profile" (relative to the job file); explicit job epochs/batch_size/max_steps take precedence.
Profile runs evaluate each epoch, retain the best validation average precision checkpoint,
stop after patience epochs, support weighted loss or train-only oversampling, freeze BERT
encoder layers, and choose a validation-only operating threshold at target recall.
Automatic batch reduction is delegated to Transformers on CUDA; it does not guarantee
that the requested effective batch size remains unchanged. No runtime format changes.
Keep outputs outside the checkout. The test corpus is not for tuning.

### Long messages: opt-in message-level windows

`/home/user/Mice-Trainer/tools/mice-trainer/profiles/message-windows.yaml`
enables `max_length: 512` (including special tokens) and `window_overlap: 128`
(an integer number of content tokens shared by adjacent windows). `0` enables
non-overlapping windows. Omitted/null overlap preserves legacy truncation;
existing profiles default to 512 tokens and retain their prior behavior.
The requested length must fit the actual model and tokenizer capacity.

All content tokens are covered, without decoding/retokenizing or capping window
count. One dataset item is one message bag, not a labeled window. The binary
logit margin is max-pooled over its windows; cross-entropy uses only the message
label. A positive message does not label every window positive. This is weak
message-level supervision, not a claim that the highest-scoring window is a
human-annotated threat fragment. Weighted loss and oversampling operate on
messages. Batch size counts messages, so long bags increase VRAM use; automatic
batch reduction cannot guarantee that even a single extremely long bag fits.

Validation/early stopping, threshold selection and test metrics all use one
max-aggregated probability per original message. Test is never used to choose
the threshold. The same tokenization/max aggregation is used by `_scores`,
CLI inference and experiment finalization.

The versioned `text_processing` contract is stored in training metrics and ZIP
manifest, and as `mice_text_processing` in Hugging Face config/checkpoints.
Loading verifies manifest/config agreement. Context overrides are rejected for
these models to avoid silently invalidating the calibrated threshold. Legacy
artifacts without this metadata continue to use their existing inference path.
MICE must use the matching updated runtime before deploying window-trained
artifacts; an old runtime that ignores this contract would still truncate.
This Trainer change does not update or deploy the production MICE installation.

## Local dataset CLI (trainer branch)

```bash
python tools/mice-trainer/trainer.py dataset import --format eml --input ~/mail/positive --label CATEGORY --output ~/mice-trainer-data/datasets/positive.jsonl
python tools/mice-trainer/trainer.py dataset import --format eml --input ~/mail/negative --negative --output ~/mice-trainer-data/datasets/negative.jsonl
python tools/mice-trainer/trainer.py dataset merge --inputs positive.jsonl negative.jsonl --output merged.jsonl
python tools/mice-trainer/trainer.py dataset audit --input merged.jsonl --output audit.json --grouped-output grouped.jsonl
python tools/mice-trainer/trainer.py dataset inspect --input grouped.jsonl
python tools/mice-trainer/trainer.py dataset split --input grouped.jsonl --category CATEGORY --output locked.jsonl
```
All paths must be local and outputs must not exist. EML import uses decoded subject and
one plain/HTML body, not attachments; thread IDs are grouping hints, not proof of independence.
Labels must be supplied by a trusted annotator. CSV expects labels as a JSON list unless
explicit defaults are supplied. Exact duplicates are merged and conflicting labels rejected.
Audit reports character n-gram similarity candidates, not semantic equivalence; review
clusters manually before locking the split. Optional grouped-output joins candidate groups
transitively and refuses to regroup an existing split. The single-category split uses five
stratified group folds (3 train, 1 validation, 1 test) and fails when groups lack class coverage.
The output SHA-256 identifies dataset versions. No originals are overwritten; keep all mail
and derived datasets/reports outside Git. CSV exports contain raw mail text: treat as confidential
and do not open as an executable spreadsheet with untrusted formula cells.

## Agent-driven experiments and locked final evaluation

```bash
python tools/mice-trainer/trainer.py experiment run --dataset /path/to/locked.jsonl --category CATEGORY \\
  --profiles tools/mice-trainer/profiles/baseline.yaml tools/mice-trainer/profiles/small-dataset.yaml \\
  --device cuda --folds 5 --output /path/to/new-suite
python tools/mice-trainer/trainer.py experiment compare --suite /path/to/new-suite
# Select a single profile from development metrics before evaluating test:
python tools/mice-trainer/trainer.py experiment finalize --suite /path/to/new-suite --profile-index 1
python tools/mice-trainer/trainer.py experiment runs --root /path/to/suites
```
The suite snapshots dataset, resolved profiles and fold assignments with SHA-256 hashes.
Folds=1 uses the original train/validation split. Folds=3 or 5 perform grouped CV on
train+validation only; every fold preserves the original test set. Development training
never scores test, does not create an import package, and is ineligible for deployment.
Profile comparisons report per-fold and mean validation average precision, recall,
precision and confusion counts. Select a profile explicitly, not by inspecting test.
Finalization writes a selection lock before training/scoring, and cannot be repeated
in the same suite. In CV mode it refits the selected profile on the original train split
and selects checkpoint and threshold on original validation. The final model is tested
once, using native CPU scoring with the locked threshold. Only if the predeclared F1
and recall gates pass on validation and test is the native models.zip written.
This is a procedural holdout, not access control: the agent must not read test labels
or start fresh suites to tune against a spent holdout. Use new independently collected
mail for subsequent unbiased acceptance. IDs, scores, false positives/negatives and
all local files remain outside Git. Near-duplicate audits are not semantic guarantees.
Lightweight tests run in the existing GitHub Actions `code-checks.yml` on push and PR
to `trainer/main`: source syntax, CLI help/dry-run, synthetic imports/exports,
deduplication, grouped splits/CV, metrics, balancing and native package metadata.
No neural dependencies, model downloads, containers or real training are allowed.
Real CUDA training, early stopping/OOM behavior and native weight reload/parity remain
deferred to an explicitly requested GPU-host acceptance run. Do not repeat successful
Actions locally. Profile training requires explicit `--device cuda`, never CPU fallback.
Use the independent `/home/user/Mice-Trainer` checkout on both computers and sync
`trainer/main` with `git pull --ff-only`; keep all datasets and results outside Git.
