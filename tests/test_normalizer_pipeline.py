from unittest.mock import patch

from app.normalizer_pipeline import (
    apply_input_exclusions, exclude_evidence, normalized_input, preview, source_window,
)
from app.rut5_normalizer import restore, safe_candidate
from app.semantic_text import prepare
from app.text_normalizer import normalize, normalized_variant


def config(**kwargs):
    return {"enabled": True, "apply_neural": True, "sensitivity": "high", **kwargs}


def test_mixed_scripts_and_protected_technical_fields():
    text = "бOmBa б_о_м_б_а office mail@exaмple.org AB-123"
    recovered, spans, markers = normalized_variant(text, "high")
    assert recovered.casefold().startswith("бомба бомба ")
    assert recovered.endswith("office mail@exaмple.org AB-123")
    assert len(spans) == len(recovered)
    assert spans[0][0] == 0
    assert "mixed_script_or_digits" in markers
    assert "separated_letters" in markers


def test_normalized_semantic_input_no_morphology_and_source_mapping():
    original = "б-о-м-б-а и обычными словами"
    prepared = prepare(original)
    assert normalized_input(prepared, {}) is prepared
    result = normalized_input(prepared, config())
    assert result == "бомба и обычными словами"
    assert result.source == original
    assert result.original_span(0, 5) is None
    assert source_window(result, prepared, 0, 5) == (0, 9)
    start = result.index("обычными")
    assert result.original_span(start, start+8)["text"] == "обычными"


def test_rule_exclusion_legacy_off_and_input_mask_preserves_offsets():
    text = prepare("Привет медвед, медведь и МЕДВЕД!")
    legacy = {"exclude_phrases": ["медвед"]}
    assert apply_input_exclusions(text, legacy) is text
    masked = apply_input_exclusions(text, {**legacy, "ml_exclusion_mode": "input"})
    assert masked == "Привет       , медведь и       !"
    assert len(masked) == len(text)
    assert text.source == masked.source
    assert masked.stats["ml_exclusions"]["count"] == 2
    assert masked.original_span(7, 13) is None


def test_evidence_mode_only_filters_localized_spans():
    text = prepare("медвед и слово")
    prediction = {"confidence": .95, "matched": True,
                  "threat_spans": [{"start": 0, "end": 6}, {"start": 9, "end": 14}]}
    result = exclude_evidence(prediction, text,
        {"exclude_phrases": ["медвед"], "ml_exclusion_mode": "evidence"})
    assert result["matched"] is True
    assert result["confidence"] == .95
    assert result["threat_spans"] == [{"start": 9, "end": 14}]
    assert len(prediction["threat_spans"]) == 2


def test_rut5_guard_and_preview():
    assert safe_candidate("привет мир", "Привет мир.")
    assert not safe_candidate("не согласен", "согласен")
    assert not safe_candidate("Цена 123", "Цена 124")
    assert not safe_candidate("казнить, нельзя помиловать", "казнить нельзя, помиловать")
    edits, report = restore("привет мир", [], "all", generator=lambda rows: ["Привет мир."])
    assert edits == [(0, 10, "Привет мир.")]
    assert report["accepted"] == 1
    with patch("app.rut5_normalizer.generate_batch", return_value=["Привет мир."]):
        result = preview("привет мир", config(rut5_enabled=True, rut5_scope="all"))
    assert result["model_input"] == "Привет мир."
    assert result["normalization"]["rut5"]["accepted"] == 1
    assert preview("б0мба", config(apply_neural=False))["model_input"] == "б0мба"


def test_rut5_failure_visible_and_no_silent_rewrite():
    with patch("app.rut5_normalizer.generate_batch", side_effect=RuntimeError("test")):
        result = normalized_input("б0мба", config(rut5_enabled=True))
    assert result == "бомба"
    assert result.stats["normalization"]["rut5"]["error"] == "RuntimeError"


def test_lock_matches_runtime():
    import json
    from pathlib import Path
    from app.rut5_normalizer import FILES, REVISION, WEIGHTS_SHA
    lock = json.loads((Path(__file__).resolve().parents[1] / "neural/rut5.lock.json").read_text())
    assert lock["revision"] == REVISION
    assert lock["weights_sha256"] == WEIGHTS_SHA
    assert len(WEIGHTS_SHA) == 64
    assert set(lock["files"]) == FILES
