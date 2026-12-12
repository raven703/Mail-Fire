"""Lightweight retry/metadata tests; optional numerical checks need local torch."""
from types import SimpleNamespace

import numpy as np
import pytest

from app.ml_message_windows import processing_options
from app.ml_setfit_windows import is_cuda_oom, retry_cuda, setfit_processing


def test_retry_restarts_and_does_not_swallow_other_errors():
    calls, cleanups = [], []
    def attempt(size):
        calls.append(size)
        if size > 1:
            raise RuntimeError("CUDA driver error: out of memory")
        return "fresh model"
    result, retries = retry_cuda(attempt, 4, True, lambda: cleanups.append(True))
    assert result == "fresh model" and calls == [4, 2, 1]
    assert len(retries) == len(cleanups) == 2
    for error, enabled in [("bad input", True), ("CUDA out of memory", False)]:
        def fail(size):
            raise RuntimeError(error)
        with pytest.raises(RuntimeError, match=error):
            retry_cuda(fail, 4, enabled, lambda: None)
    with pytest.raises(RuntimeError, match="memory"):
        retry_cuda(fail, 1, True, lambda: None)


def test_oom_detection():
    assert is_cuda_oom(RuntimeError("CUDA out of memory."))
    assert is_cuda_oom(RuntimeError("CUDA driver error: out of memory"))
    assert not is_cuda_oom(RuntimeError("CPU out of memory"))


def test_setfit_metadata_and_profile():
    from pathlib import Path

    from app.ml_training_options import read_profile

    profile = read_profile(Path(__file__).resolve().parents[1] / "tools/mice-trainer/profiles/setfit-windows.yaml")
    expected = {**processing_options(profile), "aggregation": "mean_embedding"}
    config = SimpleNamespace(mice_text_processing=expected)
    model = SimpleNamespace(model_body=[SimpleNamespace(auto_model=SimpleNamespace(config=config))])
    assert setfit_processing(model) == expected
    config.mice_text_processing = {**expected, "supervision": "window"}
    with pytest.raises(ValueError):
        setfit_processing(model)


def test_message_pooling_and_gradient():
    torch = pytest.importorskip("torch")
    from test_message_windows import Tokenizer

    from app.ml_setfit_windows import message_embedding

    class Body(torch.nn.Module):
        device = "cpu"
        tokenizer = Tokenizer()
        def __init__(self):
            super().__init__()
            self.weight = torch.nn.Parameter(torch.tensor(1.0))
        def forward(self, tokens):
            return {"sentence_embedding": tokens["input_ids"][:, 1:2].float() * self.weight}
    body = Body()
    bag = [body.tokenizer.prepare_for_model([i]) for i in [1, 3, 5]]
    pooled = message_embedding(body, bag, 2, checkpoint=True)
    assert pooled.item() == 3
    pooled.sum().backward()
    assert body.weight.grad.item() == 3
    np.testing.assert_allclose(message_embedding(body, bag, 1).detach().numpy(), pooled.detach().numpy())