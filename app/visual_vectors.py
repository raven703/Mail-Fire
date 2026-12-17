"""Local DINOv2-small FP32 features and optional geometric verification."""
import hashlib
from functools import lru_cache
from itertools import islice
from pathlib import Path
import io
import os

SHA = "83141175ec78b4ff9a2bb58a4c7c264ba0054d1c2e122e5a8114b79a8d4179ea"
MODEL = "dinov2-small:" + SHA + ":letterbox224-cls-regions-v1"
DIMENSIONS = 384


@lru_cache(maxsize=1)
def session():
    import onnxruntime as ort
    path = Path("/opt/embedding-models/visual/model.onnx")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA:
            raise ValueError("Visual model checksum mismatch")
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, int(os.environ.get("MICE_VISUAL_THREADS", "2")))
    options.inter_op_num_threads = 1
    model = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
    if [x.name for x in model.get_inputs()] != ["pixel_values"] or "last_hidden_state" not in [x.name for x in model.get_outputs()]:
        raise ValueError("Unexpected visual model contract")
    return model


def decode(raw):
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as image:
        if image.width * image.height > 4_000_000:
            raise ValueError("Visual raster limit")
        return image.convert("RGB")


def regions(image):
    """Whole page plus overlapping multiscale crops and local contour proposals."""
    import cv2
    import numpy as np
    w, h = image.size
    boxes = [(0, 0, w, h)]
    for scale, steps in ((.6, 3), (.3, 5)):
        cw, ch = max(32, round(w*scale)), max(32, round(h*scale))
        if cw >= w or ch >= h:
            continue
        for y in range(steps):
            for x in range(steps):
                left = round((w-cw)*x/(steps-1))
                top = round((h-ch)*y/(steps-1))
                boxes.append((left, top, left+cw, top+ch))
    rgb = np.asarray(image)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    contours = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    candidates = []
    for c in contours:
        x, y, a, b = cv2.boundingRect(c)
        if min(a,b) >= 32 and .001 <= a*b/(w*h) <= .45 and .25 <= a/b <= 4:
            pad = round(max(a,b)*.15)
            candidates.append((a*b, (max(0,x-pad), max(0,y-pad), min(w,x+a+pad), min(h,y+b+pad))))
    boxes.extend(box for _, box in sorted(candidates, reverse=True)[:12])
    return list(dict.fromkeys(boxes))


def embeddings(images):
    import numpy as np
    from PIL import Image, ImageOps
    model = session()
    mean = np.array([.485,.456,.406], dtype=np.float32)
    std = np.array([.229,.224,.225], dtype=np.float32)
    def prepare(image):
        # Preserve aspect ratio and full image rather than center-cropping stamps.
        image = ImageOps.contain(image, (224,224), Image.Resampling.BICUBIC)
        canvas = Image.new("RGB", (224,224), "white")
        canvas.paste(image, ((224-image.width)//2,(224-image.height)//2))
        return ((np.asarray(canvas, dtype=np.float32)/255 - mean)/std).transpose(2,0,1)
    fixed = model.get_inputs()[0].shape[0]
    if isinstance(fixed, int) and fixed != 1:
        raise ValueError("Unsupported fixed visual batch")
    batch_size = 1 if fixed == 1 else 8
    iterator = iter(images)
    while batch := list(islice(iterator, batch_size)):
        value = np.stack([prepare(image) for image in batch])
        out = model.run(["last_hidden_state"], {"pixel_values": np.ascontiguousarray(value)})[0]
        if out.ndim != 3 or out.shape[0] != len(batch) or out.shape[2] != DIMENSIONS or out.dtype != np.float32:
            raise ValueError("Invalid FP32 visual embedding shape")
        for vector in out[:,0]:
            norm = np.linalg.norm(vector)
            if not np.isfinite(vector).all() or not np.isfinite(norm) or norm <= 0:
                raise ValueError("Invalid visual embedding")
            yield (vector/norm).tolist()


def verify(sample, candidate):
    """ORB + RANSAC; failure to confirm is not a claim of authenticity."""
    import cv2
    import numpy as np
    orb = cv2.ORB_create(nfeatures=1200)
    def features(image):
        return orb.detectAndCompute(cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY), None)
    a, da = features(sample)
    b, db = features(candidate)
    if da is None or db is None or len(da) < 8 or len(db) < 8:
        return {"confirmed": False, "inliers": 0}
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    good = [pair[0] for pair in pairs if len(pair)==2 and pair[0].distance < .75*pair[1].distance]
    if len(good) < 8:
        return {"confirmed": False, "inliers": 0}
    src = np.float32([a[m.queryIdx].pt for m in good])
    dst = np.float32([b[m.trainIdx].pt for m in good])
    matrix, mask = cv2.findHomography(src, dst, cv2.RANSAC, 4.)
    n = int(mask.sum()) if mask is not None else 0
    if matrix is None or not np.isfinite(matrix).all() or n < 8 or n/len(good) < .35:
        return {"confirmed": False, "inliers": n}
    w,h = sample.size
    corners = cv2.perspectiveTransform(np.float32([[[0,0],[w,0],[w,h],[0,h]]]), matrix)[0]
    area = abs(cv2.contourArea(corners))
    confirmed = bool(np.isfinite(corners).all() and cv2.isContourConvex(corners) and
                     .005*candidate.width*candidate.height <= area <= 2*candidate.width*candidate.height)
    return {"confirmed": confirmed, "inliers": n, 'inlier_ratio': n / len(good)}
