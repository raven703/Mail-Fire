"""Local-only release preflight. Metadata/file checks, never model imports."""
import ast
import hashlib
import json
import os
import struct
import subprocess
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


def horizon(source, containers):
    integration = source / "app/horizon.py"
    model, revision = constant(integration, "MODEL"), constant(integration, "REVISION")
    errors = []
    for root in candidates(containers, "MICE_OFFLINE_HORIZON_DIR", "/opt/horizon", "horizon"):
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


def preflight(source, containers):
    """Fail before release builds, DB export or heavyweight Docker export."""
    errors, models = [], []
    try:
        models.append(horizon(source, containers))
        print("Horizon local upstream checkpoint confirmed: " + json.dumps(models[-1]), flush=True)
    except RuntimeError as exc:
        errors.append(str(exc))
    semantic_model = constant(source / "records/semantic.py", "MODEL")
    semantic_image = os.environ.get("MICE_OFFLINE_SEMANTIC_IMAGE", "mice-semantic:latest")
    found = subprocess.run(["docker", "image", "inspect", semantic_image], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if found.returncode:
        errors.append("Semantic Reference requires local fastembed==0.9.1 runtime image; unavailable: " + semantic_image +
                      ". Neural is not a substitute (fastembed is absent). No package installation/build/download attempted")
    # Use the existing fastembed cache format; never substitute a PyTorch checkpoint.
    cache = os.environ.get("MICE_OFFLINE_SEMANTIC_DIR")
    if not cache:
        errors.append("Semantic Reference ONNX cache for " + semantic_model +
                      " is not configured/found. Supply MICE_OFFLINE_SEMANTIC_DIR pointing to a complete local fastembed cache")
    elif not Path(cache).is_dir() or not any(Path(cache).rglob("*.onnx")):
        errors.append("Semantic Reference ONNX weights missing: " + cache)
    else:
        # Presence of arbitrary ONNX files is not proof of fastembed identity/revision.
        errors.append("Semantic cache requires confirmed fastembed resolver/revision metadata from its local runtime image; "
                      "generic ONNX presence is insufficient. No unverified checkpoint will be packaged")
    report = {"models": models, "semantic_model": semantic_model, "errors": errors,
              "downloads": False, "application_execution": False}
    if errors:
        raise RuntimeError("Full offline detector preflight failed:\n- " + "\n- ".join(errors))
    return report