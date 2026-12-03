"""Local-only release preflight. Metadata/file checks, never model imports."""
import ast
import hashlib
import json
import os
import struct
import shutil
from pathlib import Path

from build_bundle import sha


def constant(path, name):
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise RuntimeError(f"Missing integration constant {name}: {path}")


def candidates(containers, variable, target, model_name):
    """Explicit override, actual deployment mounts, then local model repositories."""
    paths = []
    if os.environ.get(variable):
        return [Path(os.environ[variable]).expanduser().resolve()]
    for container in containers.values():
        for mount in container["Mounts"]:
            if mount["Type"] == "bind" and mount["Destination"] == target:
                paths.append(Path(mount["Source"]))
    home = Path.home()
    for pattern in (f"*/models/{model_name}", f"*/optional-models/{model_name}",
                    f".cache/huggingface/hub/models--{model_name}/snapshots/*"):
        paths.extend(sorted(home.glob(pattern)))
    return list(dict.fromkeys(paths))


def base_candidates(source, containers, engine):
    """Prefer explicit overrides and mounted paths, then bounded local roots."""
    override = os.environ.get("MICE_OFFLINE_" + engine.upper() + "_DIR")
    if override:
        return [Path(override).expanduser().resolve()]
    paths = []
    for container in containers.values():
        for mount in container.get("Mounts", []):
            if mount["Type"] == "bind" and mount["Destination"] == "/opt/neural-models":
                paths.append(Path(mount["Source"]) / engine)
            elif mount["Type"] == "bind" and mount["Destination"] == "/opt/neural-models/" + engine:
                paths.append(Path(mount["Source"]))
    for root in (source, source.parent / "Mice", source.parent / "Mail-Fire"):
        for folder in ("data/models", "offline-models", "models", "optional-models"):
            paths.append(root / folder / engine)
    if engine == "setfit":
        paths.extend(base_candidates(source, containers, "rubert"))
    return list(dict.fromkeys(path.resolve() for path in paths))


BASE_FILES = (
    "config.json", "tokenizer_config.json", "tokenizer.json", "vocab.txt",
    "special_tokens_map.json", "added_tokens.json", "modules.json",
    "sentence_bert_config.json", "config_sentence_transformers.json",
    "1_Pooling/config.json",
)


def inspect_base(root, engine):
    """Allowlist model files only, not the surrounding cache/training corpus."""
    if not root.is_dir():
        raise ValueError("not a model directory")
    names = [name for name in BASE_FILES if (root / name).is_file()]
    weights = next((name for name in ("model.safetensors", "pytorch_model.bin")
                    if (root / name).is_file()), None)
    if not weights or not {"config.json", "tokenizer_config.json"} <= set(names):
        raise ValueError("missing model weights/config/tokenizer configuration")
    if not {"tokenizer.json", "vocab.txt"} & set(names):
        raise ValueError("missing tokenizer vocabulary")
    if engine == "setfit" and not {"modules.json", "1_Pooling/config.json"} <= set(names):
        raise ValueError("missing SentenceTransformer modules/pooling metadata")
    names.append(weights)
    digests = {}
    for name in names:
        path = root / name
        if not path.resolve().is_relative_to(root.resolve()) or not path.stat().st_size:
            raise ValueError("unsafe or empty model file: " + name)
        if path.suffix == ".json":
            with path.open() as stream:
                json.load(stream)
        digests[name] = sha(path)
    config = json.loads((root / "config.json").read_text())
    if not isinstance(config, dict) or (engine == "rubert" and config.get("model_type") != "bert"):
        raise ValueError("invalid model configuration")
    if engine == "setfit":
        modules = json.loads((root / "modules.json").read_text())
        if not isinstance(modules, list) or not any(
            m.get("type") == "sentence_transformers.models.Pooling"
            and m.get("path") == "1_Pooling" for m in modules if isinstance(m, dict)
        ):
            raise ValueError("unsupported SentenceTransformer pooling layout")
    return {"engine": engine + "-base", "required": True, "storage": "bind",
            "source": str(root), "target": "/opt/neural-models/" + engine, "files": digests}


def neural_bases(source, containers):
    result = []
    for engine in ("rubert", "setfit"):
        errors = []
        for root in base_candidates(source, containers, engine):
            try:
                result.append(inspect_base(root, engine))
                break
            except (OSError, ValueError, TypeError) as exc:
                errors.append(str(root) + ": " + str(exc))
        else:
            raise RuntimeError("Missing complete local " + engine + " base; set MICE_OFFLINE_"
                               + engine.upper() + "_DIR. " + "; ".join(errors))
    return result


def stage_neural_bases(models, stage):
    """One physical copy per identical checkpoint; two read-only bind targets."""
    mounts = []
    for model in models:
        if model["engine"] not in {"rubert-base", "setfit-base"}:
            continue
        identity = hashlib.sha256(json.dumps(model["files"], sort_keys=True).encode()).hexdigest()
        dest = stage / "models" / "base" / identity
        if not dest.exists():
            dest.mkdir(parents=True)
            dest.chmod(0o755)
            for name, digest in model["files"].items():
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.parent.chmod(0o755)
                shutil.copyfile(Path(model["source"]) / name, target)
                target.chmod(0o644)
                if sha(target) != digest:
                    raise RuntimeError("Base model changed during copying: " + name)
        for name, digest in model["files"].items():
            if sha(dest / name) != digest:
                raise RuntimeError("Staged base checksum mismatch: " + name)
        model["directory"] = dest.relative_to(stage).as_posix()
        mounts.append({"Type": "bind", "Source": str(dest),
                       "Destination": model["target"], "RW": False})
    return mounts


def horizon(source, containers):
    integration = source / "app/horizon.py"
    model, revision = constant(integration, "MODEL"), constant(integration, "REVISION")
    errors = []
    paths = candidates(containers, "MICE_OFFLINE_HORIZON_DIR", "/opt/horizon", "horizon")
    if not os.environ.get("MICE_OFFLINE_HORIZON_DIR"):
        paths += [source / "offline-models/horizon", source / "data/models/horizon",
                  source.parent / "horizon-pr39-assets/checkpoint"]
    for root in dict.fromkeys(paths):
        try:
            names = ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")
            digests = {}
            for name in names:
                path = root / name
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError("missing " + name)
                metadata = root / ".cache/huggingface/download" / (name + ".metadata")
                if metadata.is_file():
                    lines = metadata.read_text().splitlines()
                    if len(lines) < 2 or lines[0] != revision:
                        raise ValueError("unconfirmed revision: " + name)
                    digest = sha(path)
                    if len(lines[1]) == 64:
                        actual = digest
                    else:
                        raw = path.read_bytes()
                        actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
                    if actual != lines[1]:
                        raise ValueError("download identity mismatch: " + name)
                else:
                    raise ValueError("missing local download revision/hash metadata: " + name)
                digests[name] = sha(path)
            config = json.loads((root / "config.json").read_text())
            if config.get("model_type") != "modernbert" or config.get("architectures") != ["ModernBertForSequenceClassification"]:
                raise ValueError("unsupported Horizon architecture")
            if config.get("id2label") != {"0": "not_entailment", "1": "entailment"}:
                raise ValueError("Horizon requires binary entailment labels")
            with (root / "model.safetensors").open("rb") as stream:
                size = struct.unpack("<Q", stream.read(8))[0]
                if not 2 <= size <= 16 * 1024**2:
                    raise ValueError("invalid safetensors header")
                tensors = json.loads(stream.read(size))
            end = (root / "model.safetensors").stat().st_size - 8 - size
            for key, tensor in tensors.items():
                if key != "__metadata__":
                    start, stop = tensor["data_offsets"]
                    if not 0 <= start <= stop <= end:
                        raise ValueError("invalid safetensors tensor bounds")
            # Only the five allowlisted upstream files cross the boundary. Never eval/training.
            return {"engine": "horizon", "required": True, "model": model, "revision": revision,
                    "source": str(root), "target": "/opt/horizon", "files": digests,
                    "format": "safetensors/ModernBertForSequenceClassification", "activation_default": False}
        except (ValueError, OSError, KeyError, struct.error) as exc:
            errors.append(str(root) + ": " + str(exc))
    raise RuntimeError("Horizon checkpoint unavailable/unconfirmed for " + model + "@" + revision + "; " + "; ".join(errors))


def preflight(source, containers, cache):
    """Fail before release builds, DB export or heavyweight Docker export."""
    errors, models = [], []
    try:
        models.append(horizon(source, containers))
        print("Horizon local upstream checkpoint confirmed: " + json.dumps(models[-1]), flush=True)
    except RuntimeError as exc:
        errors.append(str(exc))
    try:
        models.extend(neural_bases(source, containers))
    except RuntimeError as exc:
        errors.append(str(exc))
    semantic_model = constant(source / "records/semantic.py", "MODEL")
    try:
        cache = Path(cache)
        metadata = json.loads((cache / "SEMANTIC.json").read_text())
        if metadata["model"] != semantic_model or metadata["fastembed"] != "0.9.1":
            raise ValueError("Semantic identity/version mismatch")
        if metadata["repository"] != "Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q":
            raise ValueError("Repository does not match FastEmbed 0.9.1 model registry")
        if len(metadata["revision"]) != 40:
            raise ValueError("Semantic revision must be pinned")
        if metadata["lock_sha256"] != sha(source / "requirements.semantic.lock"):
            raise ValueError("Semantic dependency lock changed; explicitly prepare new local wheels")
        if not any(n.endswith("model_optimized.onnx") for n in metadata["files"]):
            raise ValueError("Semantic ONNX weights absent")
        for name in ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "refs/main"):
            if not any(n.endswith("/" + name) for n in metadata["files"]):
                raise ValueError("Semantic cache missing required file: " + name)
        for group, folder in (("files", "models"), ("wheels", "wheels")):
            for name, digest in metadata[group].items():
                path = Path(name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError("Unsafe cached Semantic path")
                if sha(cache / folder / path) != digest:
                    raise ValueError("Semantic cached artifact checksum mismatch: " + name)
        models.append({"engine": "semantic", "required": True, "model": semantic_model,
                       "revision": metadata["revision"], "repository": metadata["repository"],
                       "files": metadata["files"], "storage": "image", "target": "/opt/embedding-models",
                       "activation_default": False})
    except (OSError, ValueError, KeyError) as exc:
        errors.append("Semantic local preparation missing/incompatible: " + str(exc) +
                      ". Run offline/prepare_semantic.py --allow-download explicitly once; build.sh never downloads")
    report = {"models": models, "semantic_model": semantic_model, "errors": errors,
              "downloads": False, "application_execution": False}
    if errors:
        raise RuntimeError("Full offline detector preflight failed:\n- " + "\n- ".join(errors))
    return report