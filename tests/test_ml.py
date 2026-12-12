import pytest

from app.ml import group_hash, infer, train


def examples():
    return [
        {
            "text": f"Секретный финансовый бюджет confidential finance forecast revenue costs номер {i}",
            "labels": ["finance"],
        }
        for i in range(100)
    ] + [
        {
            "text": f"Публичное приглашение public invitation picnic party meeting greetings номер {i}",
            "labels": ["public"],
        }
        for i in range(100)
    ]


def test_real_training_and_inference():
    artifact, metrics, eligible = train(examples())
    assert eligible
    sets = [set(v) for v in metrics["split_group_hashes"].values()]
    assert all(not a & b for i, a in enumerate(sets) for b in sets[i + 1 :])
    predictions = infer(artifact, "Секретный финансовый бюджет confidential finance forecast revenue")
    assert next(p for p in predictions if p["category"] == "finance")["matched"]
    assert metrics["test"]["finance"]["f1"] >= 0.7


def test_untrained_and_conflicting_labels():
    with pytest.raises(ValueError):
        train([])
    with pytest.raises(ValueError, match="Conflicting"):
        train([{"text": "same text", "labels": ["a"]}, {"text": "SAME   TEXT", "labels": ["b"]}])
    assert group_hash("SAME   TEXT") == group_hash("same text")


def test_development_single_category_keeps_test_closed(monkeypatch):
    import pickle

    import numpy as np
    from sklearn.pipeline import Pipeline

    data = examples()
    for i, row in enumerate(data):
        row["split"] = ("train", "validation", "test")[i % 3]
        row["labels"] = [label for label in row["labels"] if label == "finance"]
    original = Pipeline.predict_proba
    calls = []
    def predict(pipeline, texts):
        assert not set(texts) & {r["text"] for r in data if r["split"] == "test"}
        calls.append(list(texts))
        return original(pipeline, texts)
    monkeypatch.setattr(Pipeline, "predict_proba", predict)
    saved = []
    artifact, metrics, eligible = train(data, evaluate_test=False, target_recall=.95,
                                       prediction_sink=lambda *args: saved.append(args))
    assert not eligible and metrics["development_only"] and "test" not in metrics
    assert len(calls) == len(saved) == 1 and saved[0][0:2] == ("validation", "finance")
    assert metrics["validation"]["finance"]["recall"] >= .95
    model = pickle.loads(artifact)
    vectorizer = model["pipeline"].named_steps["tfidf"]
    assert vectorizer.analyzer == "word" and vectorizer.ngram_range == (1, 2)
    # One-column multilabel training still returns two binary probability columns.
    np.testing.assert_allclose(saved[0][4], original(model["pipeline"], calls[0])[:, 1])
    from app.ml import _infer_loaded

    result = _infer_loaded(model, calls[0][0])[0]
    assert result["confidence"] == pytest.approx(saved[0][4][0])


def test_preassigned_grouped_training_keeps_semantic_groups_separate():
    data = []
    for split in ("train", "validation", "test"):
        for label in ("finance", "public"):
            for group in range(5):
                data += [
                    {"text": f"{label} scenario {split} {group} variant {variant}",
                     "labels": [label], "group_id": f"{split}:{label}:{group}", "split": split}
                    for variant in range(2)
                ]
    _, metrics, _ = train(data, min_f1=0)
    hashes = metrics["split_group_hashes"]
    lookup = {group_hash(row["text"]): row["group_id"] for row in data}
    groups = [{lookup[key] for key in values} for values in hashes.values()]
    assert all(not one & two for i, one in enumerate(groups) for two in groups[i + 1:])
    with pytest.raises(ValueError, match="crosses splits"):
        train(data + [{**data[0], "text": "different text", "split": "test"}])


def test_grouped_training_rejects_missing_class_or_conflicting_duplicate():
    data = examples()
    for row in data:
        row["group_id"] = row["labels"][0] + ":" + row["text"].split()[-1]
    _, metrics, _ = train(data, min_f1=0)
    assert sum(metrics["split_sizes"].values()) == len(data)
    with pytest.raises(ValueError, match="conflicting group or split"):
        train(data + [{**data[0], "group_id": "another"}])
    for row in data:
        row["split"] = "train" if "finance" in row["labels"] else "validation"
    with pytest.raises(ValueError, match="Every split needs examples"):
        train(data)
    for i, row in enumerate(data):
        row["split"] = "test" if i % 5 == 0 else "validation" if "finance" in row["labels"] else "train"
    with pytest.raises(ValueError, match="Insufficient positive/negative label coverage"):
        train(data)
