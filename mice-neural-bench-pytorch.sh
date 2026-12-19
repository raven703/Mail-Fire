#!/usr/bin/env bash
# Run from the MICE directory on the test stand. Optional argument: ML model ID.
set -euo pipefail
if (( $# > 1 )); then echo 'Usage: bash mice-neural-bench-pytorch.sh [MODEL_UUID]' >&2; exit 2; fi
docker compose --profile neural-inference run --rm --no-deps --pull never -T \
  --entrypoint python neural -u - "${1:-}" <<'PY'
import os
from itertools import islice
import sys
import time
from pathlib import Path
from statistics import median

# Match the worker's native thread caps before loading numerical libraries.
threads = int(os.environ.get("MICE_NEURAL_THREADS", "0"))
if threads:
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[key] = str(threads)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mice.settings")

import numpy as np
import torch


def outputs(model, windows, tokenizer, batch):
    for start in range(0, len(windows), batch):
        group = windows[start:start + batch]
        feed = tokenizer.pad(
            [{k: w[k] for k in ("input_ids", "attention_mask")} for w in group],
            padding=True, return_tensors="pt",
        )
        with torch.inference_mode():
            result = model(**feed)
        seq, token = result["logits"], result["token_logits"]
        if (tuple(seq.shape) != (len(group), 2)
                or tuple(token.shape) != (*feed["input_ids"].shape, 3)
                or not torch.isfinite(seq).all() or not torch.isfinite(token).all()):
            raise ValueError(f"Bad PyTorch output at batch={batch}")
        scores = seq.float().softmax(-1)[:, 1].cpu().numpy()
        logits = token.float().cpu().numpy()
        for i, w in enumerate(group):
            yield float(scores[i]), logits[i, :len(w["input_ids"])], w["token_indices"]


def predict(model, encoded, tokenizer, batch, text, decode_spans):
    totals = np.zeros((len(encoded["offsets"]), 3), dtype=np.float64)
    counts = np.zeros(len(totals), dtype=int)
    best = 0.0
    visited = 0
    for score, token, indices in outputs(model, encoded["windows"], tokenizer, batch):
        best = max(best, score)
        visited += 1
        # Same accumulation order as the production MultiTask path.
        for position, index in enumerate(indices):
            if index >= 0:
                totals[index] += token[position]
                counts[index] += 1
    if visited != len(encoded["windows"]) or np.any(counts == 0):
        raise ValueError("Incomplete token coverage")
    labels = (totals / np.maximum(counts[:, None], 1)).argmax(-1).tolist()
    return best, labels, decode_spans(text, encoded["offsets"], labels)


def samples(encode):
    short = "Тема: согласование. Добрый день! Встреча по отчёту перенесена на завтра."
    chunk = (
        "Коллеги, в приложении черновик отчёта. Прошу проверить даты и суммы. "
        "Анна сверит таблицу, Сергей подготовит замечания к пятнице. "
        "Письмо собрано из синтетических данных. Это учебная проверка уведомлений. "
    )
    yield "short", short, encode(short)
    for name, low, high in (("medium", 3, 5), ("long", 9, 15)):
        for count in range(1, 257):
            text = short + "\n" + chunk * count + "С уважением, тестовая группа."
            item = encode(text)
            n = len(item["windows"])
            if low <= n <= high:
                yield name, text, item
                break
            if n > high:
                raise ValueError(f"Cannot generate {name} case: artifact windows too narrow")
        else:
            raise ValueError(f"Cannot generate {name} case: not enough windows")


def main():
    import hashlib
    import math

    import django
    django.setup()
    from django.db import connection, transaction
    from app.ml_multitask import decode_spans, encode_row
    from app.ml_multitask_model import predict_rows
    from app.ml_engines import _load_binary
    from app.model_cache import ArtifactRef
    from records.models import MLModel

    requested = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        qs = MLModel.objects.filter(engine="rubert-multitask").only(
            "artifact_sha256", "artifact_size", "metrics"
        ).order_by("pk")
        if requested:
            rows = list(qs.filter(pk=requested)[:1])
        else:
            def source_models(query):
                candidates = (
                    m for m in query.iterator(chunk_size=100)
                    if not (m.metrics or {}).get("smoke_only")
                    and (m.inference_config or {}).get("backend", "pytorch") in ("pytorch", None, "")
                )
                return list(islice(candidates, 12))

            rows = source_models(qs.filter(active=True)) or source_models(qs)
        if len(rows) != 1:
            ids = ", ".join(str(m.pk) for m in rows) or "none"
            raise SystemExit(f"Select one PyTorch RuBERT MultiTask: bash mice-neural-bench-pytorch.sh MODEL_ID (found: {ids})")
        selected = rows[0]
        if not selected.artifact_sha256 or not selected.artifact_size:
            raise ValueError("Selected model has no registered source artifact")
        ref = ArtifactRef(selected.artifact_sha256, selected.artifact_size)
        raw = ref.read()
    if hashlib.sha256(raw).hexdigest() != ref.sha256:
        raise ValueError("Source archive checksum mismatch")
    meta, model, tokenizer = _load_binary(raw)
    del raw
    if meta["engine"] != "rubert-multitask":
        raise ValueError("Expected RuBERT MultiTask source artifact")
    if tokenizer.padding_side != "right" or tokenizer.pad_token_id is None:
        raise ValueError("Benchmark requires right-padding BERT")
    if next(model.parameters()).device.type != "cpu":
        raise ValueError("Benchmark requires a CPU model")
    model.eval()
    threshold = float(selected.metrics["threshold"])
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("Invalid artifact threshold")
    cpu_max = Path("/sys/fs/cgroup/cpu.max")
    quota = cpu_max.read_text().strip() if cpu_max.is_file() else "unavailable"
    print(f"PyTorch {torch.__version__} | model={selected.pk} sha={ref.sha256[:12]} "
          f"| intra={torch.get_num_threads()} inter={torch.get_num_interop_threads()} | cpu.max={quota}")
    print("Medians in ms, 5 repeats after warm-up; PyTorch + aggregation only (pretokenized).")
    print("case      windows batch calls   wall_ms    cpu_ms   speedup   parity")
    ok = True
    for name, text, encoded in samples(
        lambda value: encode_row(tokenizer, {"text": value}, model.config.mice_text_processing,
                                 model.config.max_position_embeddings)
    ):
        if not 1 <= len(encoded["windows"]) <= 24:
            raise ValueError("Outside production window limit")
        scores, labels, _, spans = predict_rows(model, tokenizer, [{"text": text}], max_windows=24)
        results = {}
        durations = {size: [] for size in (1, 2, 4)}
        for size in durations:
            results[size] = predict(model, encoded, tokenizer, size, text, decode_spans)
        for rep in range(5):
            for size in ((1, 2, 4), (2, 4, 1), (4, 1, 2))[rep % 3]:
                wall, cpu = time.perf_counter(), time.process_time()
                predict(model, encoded, tokenizer, size, text, decode_spans)
                durations[size].append(((time.perf_counter() - wall) * 1000,
                                        (time.process_time() - cpu) * 1000))
        base = median(t[0] for t in durations[1])
        n = len(encoded["windows"])
        for size in durations:
            wall = median(t[0] for t in durations[size])
            cpu = median(t[1] for t in durations[size])
            score, predicted, found = results[size]
            same = (abs(score - float(scores[0])) <= 0.0001 and predicted == labels[0]
                    and found == spans[0] and (score >= threshold) == (scores[0] >= threshold))
            ok &= same
            print(f"{name:9} {n:7d} {size:5d} {(n + size - 1) // size:5d} "
                  f"{wall:9.1f} {cpu:9.1f} {base / wall:8.2f}x {'PASS' if same else 'DIFF'}")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
PY
