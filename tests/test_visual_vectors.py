from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.visual_vectors import embeddings, regions


def test_dynamic_batches_and_normalization():
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")
    calls = []

    class Model:
        def get_inputs(self):
            return [SimpleNamespace(shape=["batch", 3, 224, 224])]

        def run(self, names, feed):
            data = feed["pixel_values"]
            calls.append(data.shape)
            return [np.ones((len(data), 2, 384), dtype=np.float32)]

    with patch("app.visual_vectors.session", return_value=Model()):
        vectors = list(embeddings(Image.new("RGB", (100, 200)) for _ in range(9)))
    assert calls == [(8, 3, 224, 224), (1, 3, 224, 224)]
    assert len(vectors) == 9
    assert np.linalg.norm(vectors[0]) == pytest.approx(1)


def test_regions_are_bounded():
    pytest.importorskip("cv2")
    Image = pytest.importorskip("PIL.Image")
    boxes = regions(Image.new("RGB", (800, 1000), "white"))
    assert boxes[0] == (0, 0, 800, 1000)
    assert 1 < len(boxes) <= 47
    assert all(0 <= a < c <= 800 and 0 <= b < d <= 1000 for a,b,c,d in boxes)
