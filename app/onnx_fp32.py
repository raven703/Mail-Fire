"""CPU-only FP32 ONNX artifacts; reuse existing tokenization and decisions.

Only explicitly exported trusted local models are supported. No remote model
code, external tensor files, quantization or silent PyTorch fallback.
"""
import hashlib
import io
import json
import math
import os
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

FORMAT = 1
BACKEND = "onnx-fp32"
SUPPORTED = {"rubert", "rubert-multitask", "setfit"}
MAX_ARTIFACT = 600 * 1024**2
OPSET = 17


def _json(raw):
    return json.dumps(raw, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _threads(key, default):
    value = int(os.environ.get(key, str(default)))
    if not 0 <= value <= 32:
        raise ValueError("Invalid ONNX thread budget")
    return value or default


def _session(graph):
    import onnxruntime as ort

    if "CPUExecutionProvider" not in ort.get_available_providers():
        raise RuntimeError("ONNX Runtime CPU provider is unavailable")
    options = ort.SessionOptions()
    options.intra_op_num_threads = _threads("MICE_NEURAL_THREADS", 2)
    options.inter_op_num_threads = _threads("MICE_NEURAL_INTEROP_THREADS", 1)
    options.execution_mode = (
        ort.ExecutionMode.ORT_PARALLEL if options.inter_op_num_threads > 1
        else ort.ExecutionMode.ORT_SEQUENTIAL
    )
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(graph, sess_options=options, providers=["CPUExecutionProvider"])


def _check_graph(graph):
    import onnx

    model = onnx.load_model_from_string(graph)
    if any(entry.domain not in ("", "ai.onnx") for entry in model.opset_import):
        raise ValueError("Custom ONNX domains are not supported")
    def tensor_check(tensor):
        if tensor.data_location == onnx.TensorProto.EXTERNAL or tensor.external_data:
            raise ValueError("External ONNX tensor files are forbidden")
        if tensor.data_type in (onnx.TensorProto.FLOAT16, onnx.TensorProto.BFLOAT16,
                               onnx.TensorProto.DOUBLE):
            raise ValueError("Only FP32 floating point weights are supported")

    def graph_check(graph):
        if graph.sparse_initializer:
            raise ValueError("Sparse initializers are not supported")
        for tensor in graph.initializer:
            tensor_check(tensor)
        for node in graph.node:
            if node.domain not in ("", "ai.onnx") or node.op_type in {
                    "QuantizeLinear", "DequantizeLinear", "DynamicQuantizeLinear",
                    "MatMulInteger", "QLinearMatMul", "ConvInteger", "QLinearConv"}:
                raise ValueError("Nonstandard or quantized ONNX graph")
            for attr in node.attribute:
                if attr.type == onnx.AttributeProto.TENSOR:
                    tensor_check(attr.t)
                elif attr.type == onnx.AttributeProto.TENSORS:
                    for tensor in attr.tensors:
                        tensor_check(tensor)
                elif attr.type == onnx.AttributeProto.GRAPH:
                    graph_check(attr.g)
                elif attr.type == onnx.AttributeProto.GRAPHS:
                    for subgraph in attr.graphs:
                        graph_check(subgraph)
                elif attr.type in (onnx.AttributeProto.SPARSE_TENSOR, onnx.AttributeProto.SPARSE_TENSORS):
                    raise ValueError("Sparse ONNX attributes are not supported")
    if model.functions or model.training_info:
        raise ValueError("Only frozen standard ONNX inference graphs are supported")
    graph_check(model.graph)
    onnx.checker.check_model(model)
    return model


def _head_metadata(model):
    """The native SetFit trainer uses a binary sklearn logistic regression head."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    head = model.model_head
    if type(head) is not LogisticRegression or list(head.classes_) != [0, 1]:
        raise ValueError("Unsupported SetFit classification head")
    coef = np.asarray(head.coef_)
    intercept = np.asarray(head.intercept_)
    if coef.ndim != 2 or coef.shape[0] != 1 or intercept.shape != (1,) or not (
            np.isfinite(coef).all() and np.isfinite(intercept).all()):
        raise ValueError("Invalid SetFit binary head")
    return {"coef": coef.tolist(), "intercept": intercept.tolist(),
            "dtype": str(coef.dtype), "normalize": bool(model.normalize_embeddings)}


def export_loaded(loaded, source_sha, *, horizon=False, smoke_report=None):
    """Export a loaded source to a bounded archive containing no source weights."""
    import numpy as np
    import torch

    meta, model, tokenizer = loaded
    engine = meta["engine"]
    if engine not in SUPPORTED | {"horizon"} or (engine == "horizon") != horizon:
        raise ValueError("Unsupported ONNX model architecture")
    setfit = engine == "setfit"
    multi = engine == "rubert-multitask"
    body = model.model_body if setfit else model
    body.to("cpu").float().eval()
    tokenizer = body.tokenizer if setfit else tokenizer
    if not tokenizer.is_fast:
        raise ValueError("ONNX requires a local fast tokenizer")
    transformer = body[0].auto_model if setfit else body
    config = transformer.config
    limit = min(int(config.max_position_embeddings), int(tokenizer.model_max_length))
    if engine in {"rubert", "rubert-multitask", "setfit"}:
        embeddings = transformer.embeddings if setfit else transformer.bert.embeddings
        limit = min(limit, embeddings.position_embeddings.num_embeddings)
    if not 3 <= limit <= 4096:
        raise ValueError("Invalid ONNX model context limit")
    inputs = tokenizer(["проверка модели", "второй пример для экспорта"],
                       ["гипотеза", "проверка"] if horizon else None,
                       return_tensors="pt", padding=True, truncation=True, max_length=min(64, limit))
    names = [name for name in ("input_ids", "attention_mask", "token_type_ids") if name in inputs]
    if names[:2] != ["input_ids", "attention_mask"]:
        raise ValueError("Unexpected ONNX tokenizer inputs")
    outputs = ["sentence_embedding"] if setfit else ["logits", "token_logits"] if multi else ["logits"]

    class Graph(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.body = body

        def forward(self, *values):
            tokens = dict(zip(names, values))
            if setfit:
                return self.body(tokens)["sentence_embedding"]
            result = self.body(**tokens)
            if multi:
                return result["logits"], result["token_logits"]
            return result.logits

    axes = {name: {0: "batch", 1: "sequence"} for name in names}
    axes.update({name: {0: "batch"} for name in outputs})
    if multi:
        axes["token_logits"][1] = "sequence"
    with tempfile.TemporaryDirectory(prefix="mice-onnx-export-") as directory:
        root = Path(directory)
        graph_path = root / "model.onnx"
        wrapper = Graph().eval()
        with torch.inference_mode():
            torch.onnx.export(wrapper, tuple(inputs[name] for name in names), str(graph_path),
                              input_names=names, output_names=outputs, dynamic_axes=axes,
                              opset_version=OPSET, dynamo=False, external_data=False,
                              do_constant_folding=True)
        if graph_path.stat().st_size > 512 * 1024**2:
            raise ValueError("ONNX graph exceeds artifact size limit")
        graph = graph_path.read_bytes()
        _check_graph(graph)
        session = _session(graph)
        # Verify dynamic axes with a single short sequence and a longer one,
        # not just the exact shape used to trace the graph.
        probes = [inputs]
        for texts in [["проверка"], ["проверка модели " * 64]]:
            probes.append(tokenizer(texts, ["гипотеза"] if horizon else None,
                                    return_tensors="pt", padding=True, truncation=True,
                                    max_length=min(128, limit)))
        close, delta = True, 0.
        for probe in probes:
            feed = {name: probe[name].cpu().numpy() for name in names}
            actual = session.run(outputs, feed)
            with torch.inference_mode():
                expected = wrapper(*(probe[name] for name in names))
            if not isinstance(expected, tuple):
                expected = (expected,)
            if len(actual) != len(expected):
                raise ValueError("ONNX output count mismatch")
            for a, b in zip(actual, expected):
                b = b.detach().cpu().numpy()
                if a.dtype != np.float32 or a.shape != b.shape or not np.isfinite(a).all() or not np.isfinite(b).all():
                    raise ValueError("ONNX graph did not produce finite FP32 outputs of the expected shape")
                close = close and bool(np.allclose(a, b, rtol=1e-4, atol=1e-5))
                delta = max(delta, float(np.max(np.abs(a.astype(np.float64) - b))))
        if smoke_report is not None:
            smoke_report.update(numerically_close=close, max_delta=delta,
                                probe_shapes=[list(probe["input_ids"].shape) for probe in probes])
        elif not close:
            raise ValueError("ONNX numerical smoke comparison failed")
        tok_dir = root / "tokenizer"
        tokenizer.save_pretrained(tok_dir)
        manifest = {"format": FORMAT, "backend": BACKEND, "source_sha256": source_sha,
                    "model": meta, "context_limit": limit,
                    "config": config.to_dict(), "inputs": names, "outputs": outputs,
                    "opset": OPSET}
        if setfit:
            manifest["setfit"] = {**_head_metadata(model),
                                  "max_length": min(limit, int(body.max_seq_length)),
                                  "lower_case": bool(getattr(body[0], "do_lower_case", False))}
            # A prompt would change SetFit's normal encode path; fail closed.
            if getattr(body, "default_prompt_name", None):
                raise ValueError("SetFit default prompts are not supported")
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("onnx.json", _json(manifest))
            archive.writestr("model.onnx", graph)
            for path in sorted(tok_dir.iterdir()):
                if not path.is_file() or path.is_symlink():
                    raise ValueError("Unsupported tokenizer file")
                archive.write(path, "tokenizer/" + path.name)
        if result.tell() > MAX_ARTIFACT:
            raise ValueError("ONNX bundle exceeds artifact size limit")
        return result.getvalue()


class OrtModel:
    """Small adapter for the existing, audited PyTorch postprocessing paths."""
    def __init__(self, session, metadata):
        self.session = session
        self.config = SimpleNamespace(**metadata["config"])
        table = SimpleNamespace(num_embeddings=metadata["context_limit"])
        embeddings = SimpleNamespace(position_embeddings=table)
        self.bert = SimpleNamespace(embeddings=embeddings)
        self.embeddings = embeddings
        self.inputs = metadata["inputs"]
        self.outputs = metadata["outputs"]
        if [item.name for item in session.get_inputs()] != self.inputs or [
                item.name for item in session.get_outputs()] != self.outputs:
            raise ValueError("ONNX graph signature mismatch")
        if any(item.type != "tensor(int64)" for item in session.get_inputs()):
            raise ValueError("Unexpected ONNX input type")
        if any(item.type != "tensor(float)" for item in session.get_outputs()):
            raise ValueError("Unexpected ONNX output type")

    def eval(self):
        return self

    def parameters(self):
        import torch
        yield torch.empty(0, device="cpu")

    def __call__(self, **tokens):
        import numpy as np
        import torch

        if "input_ids" not in tokens:
            raise ValueError("Missing model token IDs")
        feed = {}
        ids = tokens["input_ids"].detach().cpu().numpy().astype(np.int64, copy=False)
        for name in self.inputs:
            if name in tokens:
                feed[name] = tokens[name].detach().cpu().numpy().astype(np.int64, copy=False)
            elif name == "token_type_ids":
                feed[name] = np.zeros_like(ids)
            elif name == "attention_mask":
                feed[name] = np.ones_like(ids)
            else:
                raise ValueError("Missing ONNX graph input")
        result = self.session.run(self.outputs, feed)
        if any(value.dtype != np.float32 or not np.isfinite(value).all() for value in result):
            raise ValueError("Nonfinite or non-FP32 ONNX output")
        values = {name: torch.from_numpy(value) for name, value in zip(self.outputs, result)}
        return SimpleNamespace(**values) if self.outputs == ["logits"] else values


class OrtSetFitBody:
    def __init__(self, model, tokenizer, metadata):
        self.model = model
        self.tokenizer = tokenizer
        self.max_seq_length = metadata["max_length"]
        self.lower_case = metadata["lower_case"]

    def __getitem__(self, index):
        if index != 0:
            raise IndexError(index)
        return SimpleNamespace(auto_model=self.model)

    def eval(self):
        return self

    def parameters(self):
        return self.model.parameters()

    def __call__(self, tokens):
        return self.model(**tokens)


class OrtSetFit:
    def __init__(self, model, tokenizer, metadata):
        import numpy as np
        from sklearn.linear_model import LogisticRegression

        self.model_body = OrtSetFitBody(model, tokenizer, metadata)
        self.normalize_embeddings = metadata["normalize"]
        self.model_head = LogisticRegression()
        if metadata["dtype"] not in {"float32", "float64"}:
            raise ValueError("Invalid SetFit head dtype")
        self.model_head.coef_ = np.asarray(metadata["coef"], dtype=metadata["dtype"])
        self.model_head.intercept_ = np.asarray(metadata["intercept"], dtype=metadata["dtype"])
        self.model_head.classes_ = np.array([0, 1])
        self.model_head.n_features_in_ = self.model_head.coef_.shape[1]
        if self.model_head.coef_.shape[0] != 1 or self.model_head.intercept_.shape != (1,):
            raise ValueError("Invalid SetFit head shape")

    def predict_proba(self, texts):
        import numpy as np
        import torch

        body = self.model_body
        result = []
        for offset in range(0, len(texts), 8):
            batch = [str(text).strip() for text in texts[offset:offset + 8]]
            if body.lower_case:
                batch = [text.lower() for text in batch]
            tokens = body.tokenizer(batch, padding=True, truncation=True,
                                    max_length=body.max_seq_length, return_tensors="pt")
            embedding = body(tokens)["sentence_embedding"]
            if self.normalize_embeddings:
                embedding = torch.nn.functional.normalize(embedding, p=2, dim=1)
            result.extend(self.model_head.predict_proba(embedding.numpy()))
        return np.asarray(result)


def load_bundle(raw, source_sha, engine=None):
    """Load an immutable, internally produced ONNX archive. No native weights."""
    import re
    from transformers import AutoTokenizer
    from app.trainer_package import safe_entries

    if not re.fullmatch(r"[a-f0-9]{64}", source_sha) or not 0 < len(raw) <= MAX_ARTIFACT:
        raise ValueError("Invalid ONNX artifact identity or size")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = safe_entries(archive)
        if len(entries) > 40 or sum(item.file_size for item in entries) > MAX_ARTIFACT:
            raise ValueError("ONNX archive exceeds limits")
        names = {item.filename for item in entries}
        if not {"onnx.json", "model.onnx"} <= names or any(
                name not in {"onnx.json", "model.onnx"} and
                not re.fullmatch(r"tokenizer/[A-Za-z0-9_.-]+", name) for name in names):
            raise ValueError("Invalid ONNX archive contents")
        if archive.getinfo("onnx.json").file_size > 4 * 1024**2:
            raise ValueError("ONNX manifest exceeds limit")
        metadata = json.loads(archive.read("onnx.json"))
        meta = metadata["model"]
        if (metadata.get("format") != FORMAT or metadata.get("backend") != BACKEND or
                metadata.get("source_sha256") != source_sha or metadata.get("opset") != OPSET or
                meta.get("engine") not in SUPPORTED | {"horizon"} or
                (engine is not None and meta.get("engine") != engine)):
            raise ValueError("ONNX source or format mismatch")
        graph = archive.read("model.onnx")
        _check_graph(graph)
        session = _session(graph)
        del graph
        with tempfile.TemporaryDirectory(prefix="mice-onnx-tokenizer-") as directory:
            for name in names:
                if name.startswith("tokenizer/"):
                    Path(directory, name.split("/")[1]).write_bytes(archive.read(name))
            tokenizer = AutoTokenizer.from_pretrained(directory, local_files_only=True,
                                                     trust_remote_code=False, use_fast=True)
    model = OrtModel(session, metadata)
    if meta["engine"] == "setfit":
        model = OrtSetFit(model, tokenizer, metadata["setfit"])
        tokenizer = None
    return meta, model, tokenizer


def reference(config, source_sha):
    """Resolve the selected backend from a frozen model row or job snapshot."""
    from app.model_cache import ArtifactRef
    import re

    config = config or {}
    backend = config.get("backend", "pytorch")
    if backend == "pytorch":
        return None
    if backend != BACKEND:
        raise ValueError("Unknown inference backend")
    variant = config.get("onnx", {})
    validation = variant.get("validation", {})
    if (variant.get("source_sha256") != source_sha or not (validation.get("technical_passed") is True or
                ("technical_passed" not in validation and validation.get("passed") is True)) or
            not re.fullmatch(r"[a-f0-9]{64}", str(variant.get("sha256", ""))) or
            type(variant.get("size")) is not int or not 0 < variant["size"] <= MAX_ARTIFACT):
        raise ValueError("ONNX variant is unavailable or not validated")
    return ArtifactRef(variant["sha256"], variant["size"])


def infer(source, source_sha, engine, text, category, threshold, *, options=None, subject="", dual=None, exact_spans=()):
    from app.model_cache import cache
    from app.ml_engines import _infer_loaded

    # Include source identity in the decoded cache namespace. Rule bindings
    # continue using the original SHA; the variant never substitutes it.
    with cache.use(source, BACKEND + ":" + source_sha,
                   lambda raw: load_bundle(raw, source_sha, engine)) as loaded:
        if dual is not None:
            from app.ml_dual import confirm
            if engine != "rubert-multitask" or options is not None:
                raise ValueError("Dual thresholds require rubert-multitask")
            def classify(part):
                return _infer_loaded(loaded, part, category, threshold)
            return confirm(text, classify(text), threshold, dual, classify, exact_spans)
        return _infer_loaded(loaded, text, category, threshold, options=options, subject=subject)
