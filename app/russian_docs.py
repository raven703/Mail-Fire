"""Experimental offline RussianDocsOCR classifier, without OCR or ORB confirmation.

Implements the upstream DocTypeAngles preprocessing and nearest-centroid
decision contract; see docs/licenses/RussianDocsOCR-MIT.txt.
No model data or personal images are sent over the network.
"""
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path

from app.russian_docs_assets import ASSETS, MODEL

DOC_TYPES = {
    "passport_ru": ("INTPASSPORT_1997", "INTPASSPORT_2011"),
    "passport_registration": ("INTPASSPORTADDR_ALL",),
    "passport_international": ("EXTPASSPORT_2003", "EXTPASSPORTBIO_2007"),
    "driver_license": ("DL_2011", "DL_2020", "DLBACK_ALL"),
    "snils": ("SNILS_1996", "SNILS_2019"),
    "birth_certificate": ("BIRTHCERT_1998", "BIRTHCERT_2018"),
    "vehicle_registration": ("STS_1996", "STS_2019", "STSBACK_1996", "STSBACK_2019"),
}
DOC_TYPE_CHOICES = (
    ("passport_ru", "Паспорт РФ (основной разворот)"),
    ("passport_registration", "Паспорт РФ (регистрация)"),
    ("passport_international", "Заграничный паспорт"),
    ("driver_license", "Водительское удостоверение"),
    ("snils", "СНИЛС"),
    ("birth_certificate", "Свидетельство о рождении"),
    ("vehicle_registration", "Свидетельство о регистрации ТС"),
)
DEFAULT_THRESHOLD = .2
ROOT = Path("/opt/embedding-models/russian-docs")


def verify_assets(root):
    for name, (_, _, size, sha) in ASSETS.items():
        path = root / name
        if not path.is_file() or path.stat().st_size != size:
            raise ValueError("RussianDocsOCR asset missing or wrong size: " + name)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                raise ValueError("RussianDocsOCR asset checksum mismatch: " + name)


def nearest(vector, labels, centers, limits, metric):
    """Match upstream nearest-center radius and strict per-center rejection."""
    import numpy as np
    x = np.asarray(vector, dtype=np.float64).reshape(-1)
    c = np.asarray(centers, dtype=np.float64)
    limits = np.asarray(limits, dtype=np.float64).reshape(-1)
    if c.ndim != 2 or not len(c) or c.shape[1] != len(x) or len(labels) != len(c) or len(limits) != len(c):
        raise ValueError("Invalid RussianDocsOCR center shape")
    if not np.isfinite(x).all() or not np.isfinite(c).all() or not np.isfinite(limits).all():
        raise ValueError("Non-finite RussianDocsOCR output")
    if metric == "cosine":
        norm = np.linalg.norm(x)
        denominators = np.linalg.norm(c, axis=1) * norm
        similarities = np.divide(c @ x, denominators, out=np.zeros(len(c)), where=denominators > 0)
        distances = 1 - np.clip(similarities, -1, 1)
        radius = 1.
    elif metric == "euclidean":
        distances = np.linalg.norm(c - x, axis=1)
        radius = 10.
    else:
        raise ValueError("Unsupported RussianDocsOCR metric")
    idx = int(np.argmin(distances))
    distance, limit = float(distances[idx]), float(limits[idx])
    if limit <= 0 or distance > radius or distance >= limit:
        return "NONE", 0.
    label = str(labels[idx])
    return label, float(np.round(min(1., max(0., 1. - distance / limit)), 2)) if label != "NONE" else 0.


@lru_cache(maxsize=1)
def session():
    import numpy as np
    import onnxruntime as ort
    verify_assets(ROOT)
    config = json.loads((ROOT / "model.json").read_text())
    inputs, outputs = config["Inputs"], config["Outputs"]
    if len(inputs) != 1 or inputs[0]["Type"] != "Classification" or len(outputs) != 2 or outputs[0]["Type"] != "Metric":
        raise ValueError("Unexpected RussianDocsOCR model contract")
    with np.load(ROOT / "resources/centers.npz", allow_pickle=False) as data:
        labels, centers, limits = data["labels"], data["centers"], data["max_distance"]
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = max(1, int(os.environ.get("MICE_VISUAL_THREADS", "2")))
    opts.inter_op_num_threads = 1
    model = ort.InferenceSession(str(ROOT / "model.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])
    model.disable_fallback()
    inp, out = model.get_inputs(), model.get_outputs()
    if (len(inp) != 1 or len(out) != 2 or inp[0].name != inputs[0]['Name']
            or inp[0].shape != [1, *inputs[0]['Shape']] or inp[0].type != 'tensor(float)'
            or [(o.name, o.shape) for o in out] != [(o['Name'], [1, *o['Shape']]) for o in outputs]
            or set(labels) != {label for values in DOC_TYPES.values() for label in values}
            or centers.shape != (len(labels), outputs[0]['Shape'][0])):
        raise ValueError("Unexpected RussianDocsOCR graph contract")
    return model, inputs[0], outputs[0]["Metric"].lower(), labels, centers, limits


def classify(image):
    import cv2
    import numpy as np
    model, spec, metric, labels, centers, limits = session()
    inp = model.get_inputs()[0]
    # The upstream classifier expects RGB NHWC, no additional normalization.
    # OpenCV is only the exact upstream resize/padding implementation.
    w, h = map(int, spec["Shape"][:2])
    px, py = map(int, spec["PaddingSize"])
    rgb = np.asarray(image.convert("RGB"))
    rgb = cv2.copyMakeBorder(rgb, py//2, py//2, px//2, px//2, cv2.BORDER_CONSTANT,
                             value=tuple(spec["PaddingColor"]))
    value = cv2.resize(rgb, (w, h))[None, ...]
    dtypes = {"tensor(float)": np.float32, "tensor(uint8)": np.uint8}
    if inp.type not in dtypes:
        raise ValueError("Unexpected RussianDocsOCR input dtype")
    output = model.run(None, {inp.name: np.ascontiguousarray(value, dtype=dtypes[inp.type])})
    return nearest(output[0], labels, centers, limits, metric)


def candidate_boxes(image):
    """Bounded whole-page and overlapping crops; no ORB or perspective verification."""
    w, h = image.size
    boxes = [(0, 0, w, h)]
    for scale, steps in ((.65, 2), (.4, 3)):
        cw, ch = max(32, round(w * scale)), max(32, round(h * scale))
        if cw >= w or ch >= h:
            continue
        for y in range(steps):
            for x in range(steps):
                l = round((w-cw)*x/(steps-1))
                t = round((h-ch)*y/(steps-1))
                boxes.append((l, t, l+cw, t+ch))
    return list(dict.fromkeys(boxes))


def recognize(image, allowed=None, threshold=DEFAULT_THRESHOLD, *, _split=True, observe=None):
    """One best page candidate; this is not an object detector."""
    panels = separated_panels(image) if _split else []
    if panels:
        # Only whitespace-separated physical panels, never arbitrary crops of a
        # recognized document. This preserves the SNILS/birth-certificate guard.
        w, h = image.size
        result = []
        for left, top, right, bottom in panels:
            for hit in recognize(image.crop((left, top, right, bottom)), allowed, threshold, _split=False, observe=observe):
                a, b, c, d = hit['box']
                hit['box'] = [round((left + a*(right-left))/w, 6),
                              round((top + b*(bottom-top))/h, 6),
                              round((left + c*(right-left))/w, 6),
                              round((top + d*(bottom-top))/h, 6)]
                result.append(hit)
        return result
    types = {label: kind for kind, labels in DOC_TYPES.items() for label in labels}
    candidates = []
    for index, box in enumerate(candidate_boxes(image)):
        label, score = classify(image.crop(box))
        kind = types.get(label)
        if observe is not None:
            observe(label, kind, score)
        # A known full-page document wins, including a non-requested class.
        # Cropping a birth certificate/SNILS into passport-like fragments caused
        # real false positives. Crop fallback is only for an unknown full page.
        if index == 0 and kind is not None:
            if (allowed is None or kind in allowed) and score >= threshold:
                candidates.append({'doc_type': kind, 'label': label, 'score': score, 'box': box})
            break
        if kind is not None and (allowed is None or kind in allowed) and score >= threshold:
            candidates.append({"doc_type": kind, "label": label, "score": score, "box": box})
    result = []
    for hit in sorted(candidates, key=lambda x: -x["score"]):
        if any(other["doc_type"] == hit["doc_type"] for other in result):
            continue
        result.append(hit)
        break  # Page classification is not multi-object detection.
    w, h = image.size
    for hit in result:
        hit["box"] = [round(v/(w if i % 2 == 0 else h), 6) for i, v in enumerate(hit["box"])]
    return result


def separated_panels(image):
    """At most four panels separated by broad blank gutters; no new model.

    Narrow inter-line whitespace is deliberately insufficient. Overlapping,
    touching or background-filled documents remain outside this heuristic.
    """
    import numpy as np
    w, h = image.size
    if min(w, h) < 160:
        return []
    small = image.convert('L')
    small.thumbnail((800, 800))
    dark = np.asarray(small) < 235
    boxes = [(0, 0, dark.shape[1], dark.shape[0])]
    for axis in (0, 1):
        output = []
        for l, t, r, b in boxes:
            part = dark[t:b, l:r]
            occupied = part.mean(axis=1 if axis == 0 else 0) > .005
            n = len(occupied)
            runs, start = [], None
            for i, value in enumerate(list(occupied) + [True]):
                if not value and start is None:
                    start = i
                elif value and start is not None:
                    if i-start >= max(12, n*.06) and start >= n*.2 and i <= n*.8:
                        runs.append((start, i))
                    start = None
            if not runs:
                output.append((l, t, r, b))
                continue
            a, z = max(runs, key=lambda pair: pair[1]-pair[0])
            pieces = ([(l, t, r, t+a), (l, t+z, r, b)] if axis == 0 else
                      [(l, t, l+a, b), (l+z, t, r, b)])
            if all(dark[y:v, x:u].mean() > .025 for x, y, u, v in pieces):
                output.extend(pieces)
            else:
                output.append((l, t, r, b))
        boxes = output
    if len(boxes) == 1:
        return []
    return [(round(l*w/dark.shape[1]), round(t*h/dark.shape[0]),
             round(r*w/dark.shape[1]), round(b*h/dark.shape[0])) for l, t, r, b in boxes]


def rule_accepts(config, hit):
    return (config.get("method") == "russian_docs" and hit["doc_type"] in config.get("doc_types", [])
            and hit["score"] >= config.get("min_similarity", DEFAULT_THRESHOLD))
