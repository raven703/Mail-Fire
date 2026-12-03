"""Network-free, read-only packaging of an existing Compose MICE installation."""
import argparse
import base64
import copy
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
NAME = "MICE-offline-linux-amd64"
SECRETS = {"DJANGO_SECRET_KEY": "DJANGO_SECRET_KEY", "MICE_DB_PASSWORD": "MICE_DB_PASSWORD",
           "POSTGRES_PASSWORD": "MICE_DB_PASSWORD", "ADMIN_PASSWORD": "ADMIN_PASSWORD",
           "MICE_RABBIT_PASSWORD": "MICE_RABBIT_PASSWORD", "RABBITMQ_DEFAULT_PASS": "MICE_RABBIT_PASSWORD"}


def run(args, **kwargs):
    result = subprocess.run(args, stderr=subprocess.PIPE, **kwargs)
    if result.returncode:
        # Expanded Compose diagnostics may contain credentials.
        raise RuntimeError(f"{args[0]} {args[1]} failed, exit {result.returncode} (stderr withheld for privacy)")
    return result


def query(args, **kwargs):
    return json.loads(run(args, stdout=subprocess.PIPE, **kwargs).stdout)


def stream_sha(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(8 * 1024**2), b""):
        digest.update(block)
    return digest.hexdigest()


def sha(path):
    with path.open("rb") as stream:
        return stream_sha(stream)


def discover(project=None):
    ids = run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project"],
              stdout=subprocess.PIPE).stdout.decode().split()
    if not ids:
        raise RuntimeError("No Compose containers found")
    all_containers = query(["docker", "inspect", *ids])
    projects = {c["Config"]["Labels"]["com.docker.compose.project"] for c in all_containers
                if c["Config"]["Labels"].get("com.docker.compose.service") == "web"
                and "mice" in " ".join(c["Config"].get("Cmd") or [])}
    if project:
        projects &= {project}
    if len(projects) != 1:
        raise RuntimeError("Cannot uniquely identify MICE; use --project. Candidates: " + ", ".join(sorted(projects)))
    project = projects.pop()
    containers = {}
    for c in all_containers:
        labels = c["Config"]["Labels"]
        if labels.get("com.docker.compose.project") != project or labels.get("com.docker.compose.oneoff", "").lower() == "true":
            continue
        name = labels["com.docker.compose.service"]
        if name in containers:
            raise RuntimeError("Scaled/duplicate service unsupported: " + name)
        containers[name] = c
    if not {"web", "db", "rabbitmq", "migrate", "frontend"} <= containers.keys():
        raise RuntimeError("Required MICE services missing")
    if containers["web"]["State"]["Status"] != "running":
        raise RuntimeError("Web must be running for read-only export")
    return project, containers


def snapshot(containers):
    return {n: [c["Id"], c["Image"], c["State"]["StartedAt"],
                sorted(c["Mounts"], key=lambda mount: mount["Destination"])] for n, c in containers.items()}


def preflight_images(containers):
    missing = {}
    for name, container in containers.items():
        identity = container["Image"]
        if identity in missing:
            missing[identity].append(name)
            continue
        result = subprocess.run(["docker", "image", "inspect", identity],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            missing[identity] = [name]
    if missing:
        details = "; ".join(identity + " (" + ", ".join(names) + ")" for identity, names in missing.items())
        raise RuntimeError("Selected release images unavailable to Docker image inspect/save: " + details +
                           ". Supply compatible local dependency/release images; historical images are not restored")


def select_export_images(containers, plan=None):
    """Explicit offline-only selection; never change the production containers.

    Each substitution is pinned to both the observed deployment image and the
    chosen local image. A reason is mandatory and recorded in the manifest.
    """
    selected = copy.deepcopy(containers)
    substitutions = []
    for name, spec in (plan or {}).items():
        if name not in containers or set(spec) != {"from", "to", "reason"}:
            raise RuntimeError("Invalid image selection for service: " + name)
        if spec["from"] != containers[name]["Image"]:
            raise RuntimeError("Stale image selection plan: " + name)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", spec["to"]) or not spec["reason"].strip():
            raise RuntimeError("Replacement must be a full immutable ID with a reason: " + name)
        query(["docker", "image", "inspect", spec["to"]])
        selected[name]["Image"] = spec["to"]
        substitutions.append({"service": name, **spec})
        print(f"Explicit OFFLINE-ONLY image selection {name}: {spec['from']} -> {spec['to']} ({spec['reason']})", flush=True)
    return selected, substitutions


def configuration(project, containers):
    web = containers["web"]
    labels = web["Config"]["Labels"]
    source = Path(labels["com.docker.compose.project.working_dir"])
    env = os.environ.copy()
    env.update(dict(v.split("=", 1) for v in web["Config"]["Env"] if "=" in v))
    args = ["docker", "compose", "--project-directory", str(source), "--env-file", "/dev/null", "-p", project]
    for filename in labels["com.docker.compose.project.config_files"].split(","):
        if not Path(filename).is_file():
            raise RuntimeError("Missing deployment Compose file: " + filename)
        args += ["-f", filename]
    compose = query(args + ["--profile", "*", "config", "--format", "json"], env=env)
    compose.pop("name", None)
    if "llm" in containers:
        raise RuntimeError("External LLM service must be excluded explicitly; refusing to export it")
    compose["services"] = {n: s for n, s in compose["services"].items() if n in containers or n == "semantic"}
    if set(compose["services"]) - {"semantic"} != set(containers) - {"semantic"}:
        raise RuntimeError("Container services differ from deployment Compose")
    return source, compose


def safe_environment(current):
    result = {}
    for key, value in current.items():
        if key in SECRETS:
            result[key] = "${" + SECRETS[key] + "}"
        elif key == "MICE_BROKER_URL":
            result[key] = "amqp://mice:${MICE_RABBIT_PASSWORD}@rabbitmq:5672/mice"
        elif key == "MICE_CLAMAV_HOST" and value:
            raise RuntimeError("External ClamAV service is not part of the offline deployment")
        elif re.search(r"password|secret|token|credential|api.?key", key, re.I):
            raise RuntimeError("Unapproved credential key: " + key)
        else:
            if "://" in value and not re.fullmatch(r"http://(parser|ocr-parser|converter|rabbitmq|semantic):[0-9]+", value):
                raise RuntimeError("External endpoint needs offline configuration: " + key)
            result[key] = value.replace("$", "$$")
    result.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", WANDB_DISABLED="true")
    # Deployment gates permit the existing UI controls; database detector flags
    # remain OFF on installation. LLM is configured independently, never included.
    for key in ("MICE_HORIZON_INFERENCE_ENABLED", "MICE_SEMANTIC_INFERENCE_ENABLED"):
        if key in result:
            result[key] = "true"
    if "MICE_LLM_INFERENCE_ENABLED" in result:
        result["MICE_LLM_INFERENCE_ENABLED"] = "false"
    if "DJANGO_ALLOWED_HOSTS" in result:
        result.update(DJANGO_ALLOWED_HOSTS="localhost,127.0.0.1", MICE_COOKIE_SECURE="false")
    return result


def copy_models(source, dest):
    forbidden = re.compile(r"(^|/)(training|trainer|benchmark[^/]*|datasets?|eval|results[^/]*|\.git|\.cache)(/|$)", re.I)
    allowed = {".json", ".safetensors", ".bin", ".onnx", ".pkl", ".txt", ".model", ".vocab", ".tiktoken"}
    for item in sorted(source.rglob("*")):
        relative = item.relative_to(source)
        if item.is_symlink() or forbidden.search(relative.as_posix()):
            raise RuntimeError("Unsafe model mount member: " + str(relative))
        if item.is_file():
            if item.suffix.lower() not in allowed or item.name in {"training.json", "trainer_state.json"}:
                raise RuntimeError("Unapproved model file: " + str(relative))
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            target.chmod(0o644)
    for folder in [dest, *(p for p in dest.rglob("*") if p.is_dir())]:
        folder.chmod(0o755)


def convert_compose(compose, containers, stage):
    images, mounts = {}, []
    config_targets = {c.get("target") for s in compose["services"].values()
                      for c in s.get("configs", []) if isinstance(c, dict)}
    used_volumes, used_networks = set(), set()
    for name, service in compose["services"].items():
        c = containers[name]
        image = query(["docker", "image", "inspect", c["Image"]])[0]
        if image["Architecture"] != "amd64" or image["Os"] != "linux":
            raise RuntimeError("Only linux/amd64 supported: " + name)
        images[c["Image"]] = {"id": c["Image"], "size": image["Size"]}
        for entry in image["Config"].get("Env") or []:
            key, _, value = entry.partition("=")
            if value and re.search(r"password|secret|credential|api.?key", key, re.I):
                raise RuntimeError("Credential baked into image environment: " + name + "/" + key)
        for key in ("build", "profiles", "container_name", "ports", "env_file", "devices", "secrets"):
            if key in {"devices", "secrets"} and service.get(key):
                raise RuntimeError("Unsupported deployment feature: " + key)
            service.pop(key, None)
        service.update(image=c.get("ReleaseTag", c["Image"]), pull_policy="never", platform="linux/amd64")
        images[c["Image"]]["tag"] = c.get("ReleaseTag", c["Image"])
        current = dict(v.split("=", 1) for v in c["Config"]["Env"] if "=" in v)
        service["environment"] = safe_environment({k: current.get(k, str(v or ""))
                                                   for k, v in service.get("environment", {}).items()})
        volumes = []
        for mount in c["Mounts"]:
            target = mount["Destination"]
            mounts.append({"service": name, "target": target, "type": mount["Type"], "read_only": not mount["RW"]})
            if target in config_targets:
                continue
            if mount["Type"] == "volume":
                original = next((v for v in service.get("volumes", []) if v["target"] == target and v["type"] == "volume"), None)
                if not original:
                    raise RuntimeError("Unmapped named volume: " + name + ":" + target)
                used_volumes.add(original["source"])
                volumes.append({"type": "volume", "source": original["source"], "target": target, "read_only": not mount["RW"]})
            elif mount["Type"] == "bind":
                path = Path(mount["Source"])
                if not target.startswith(("/opt/", "/models/")) or mount["RW"] or not path.is_dir():
                    raise RuntimeError("Unapproved/missing model bind: " + name + ":" + target)
                if path.is_relative_to(stage / "models" / "base"):
                    # Already staged and verified by the base model preflight.
                    dest = path
                else:
                    dest = stage / "models" / hashlib.sha256(str(path).encode()).hexdigest()[:16]
                    if not dest.exists():
                        dest.mkdir(parents=True)
                        copy_models(path, dest)
                volumes.append({"type": "bind", "source": "./" + dest.relative_to(stage).as_posix(),
                                "target": target, "read_only": True, "bind": {"create_host_path": False}})
            elif mount["Type"] != "tmpfs":
                raise RuntimeError("Unsupported mount type: " + mount["Type"])
        if name == "migrate":
            volumes.append({"type": "bind", "source": ".", "target": "/bundle", "read_only": True})
        service["volumes"] = volumes
        if set(service.get("depends_on", {})) - compose["services"].keys():
            raise RuntimeError("Missing service dependency: " + name)
        used_networks.update(service.get("networks", {"default": None}))
        if name == "frontend":
            service["ports"] = ["127.0.0.1:18080:8080"]
    for name, config in compose.get("configs", {}).items():
        source = Path(config.get("file", ""))
        if source.name != "native_resource_probe.sh" or config.get("external"):
            raise RuntimeError("Unsupported Compose config: " + name)
        shutil.copy2(source, stage / "native_resource_probe.sh")
        compose["configs"][name] = {"file": "./native_resource_probe.sh"}
    compose["volumes"] = {k: {} for k in sorted(used_volumes)}
    compose["networks"] = {k: {"internal": True} for k in sorted(used_networks)}
    compose["networks"]["edge"] = {"internal": False}
    compose["services"]["frontend"]["networks"] = {"default": None, "edge": None}
    return images, mounts


def audit_images(path, expected):
    """Validate image/config/layer digests and inspect even deleted lower-layer data."""
    forbidden = re.compile(r"(^|/)(\.env(?:\.[^/]*)?|id_rsa|id_ed25519|test-data|Trainer|reports?|datasets?|attachments?|"
                           r"incidents?|maildir|benchmark[^/]*|results[^/]*|training\.json|trainer_state\.json)(/|$)|\.(eml|msg|mbox)$", re.I)
    with tarfile.open(path, "r:*") as archive:
        members = set(archive.getnames())
        # Docker's containerd store can identify an image by OCI manifest digest,
        # rather than the legacy configuration digest. Verify those blobs too.
        expected_configs = set()
        def resolve_config(identity):
            blob = "blobs/sha256/" + identity.removeprefix("sha256:")
            if blob not in members:
                return {identity}
            raw = archive.extractfile(blob).read()
            if "sha256:" + hashlib.sha256(raw).hexdigest() != identity:
                raise RuntimeError("OCI identity checksum mismatch")
            meta = json.loads(raw)
            if "manifests" in meta:
                result = set()
                for child in meta["manifests"]:
                    platform = child.get("platform", {})
                    if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
                        result.update(resolve_config(child["digest"]))
                return result
            return {meta.get("config", {}).get("digest", identity)}
        for identity in expected:
            expected_configs.update(resolve_config(identity))
        manifests = json.load(archive.extractfile("manifest.json"))
        found, checked, inventories = set(), {}, []
        for entry in manifests:
            config_data = archive.extractfile(entry["Config"]).read()
            identity = "sha256:" + hashlib.sha256(config_data).hexdigest()
            found.add(identity)
            config = json.loads(config_data)
            diffs = config.get("rootfs", {}).get("diff_ids", [])
            if len(entry["Layers"]) != len(diffs):
                raise RuntimeError("Image layer count mismatch: " + identity)
            inventory = set()
            for layer, diff in zip(entry["Layers"], diffs):
                if layer in checked:
                    if checked[layer][0] != diff:
                        raise RuntimeError("Inconsistent shared layer digest")
                    inventory.update(checked[layer][1])
                    continue
                with archive.extractfile(layer) as stream:
                    magic = stream.read(2)
                with archive.extractfile(layer) as stream:
                    if magic == b"\x1f\x8b":
                        with gzip.GzipFile(fileobj=stream) as decompressed:
                            digest = "sha256:" + stream_sha(decompressed)
                    else:
                        digest = "sha256:" + stream_sha(stream)
                if digest != diff:
                    raise RuntimeError("Image layer checksum mismatch: " + identity)
                files = set()
                with tarfile.open(fileobj=archive.extractfile(layer), mode="r|*") as filesystem:
                    for member in filesystem:
                        name = member.name.lstrip("./")
                        if ".." in PurePosixPath(member.name).parts or member.name.startswith("/"):
                            raise RuntimeError("Unsafe image layer path: " + identity)
                        # OS/library test code is not customer testing output.
                        application_code = name.startswith(("app/scripts/", "app/records/", "app/pipeline/")) and name.endswith(".py")
                        dependency = name.startswith("app/.venv/lib/") and "/site-packages/" in name
                        if member.isfile() and not application_code and not dependency and not name.startswith(("usr/", "lib/", "bin/", "sbin/")) and forbidden.search(name):
                            raise RuntimeError("Prohibited data in existing image " + identity[:24] + ": " + name +
                                               ". Cannot strip layers without changing images; clean images required")
                        if member.isfile() and member.size > 0:
                            files.add(name)
                checked[layer] = (digest, files)
                inventory.update(files)
            inventories.append({"tags": entry.get("RepoTags") or [], "config": identity, "files": inventory})
        if found != expected_configs:
            raise RuntimeError("Docker save identities differ from deployed images")
    return {"images": len(found), "layers": len(checked), "privacy_audit": "passed",
            "inventories": inventories}


def required_models(containers, data, verification, stage, detector_plan):
    """Presence only. Never imports model libraries or performs inference."""
    result = list(data["models"])
    result.extend({k: v for k, v in model.items() if k != "source"}
                  for model in detector_plan["models"] if model["engine"] in {"rubert-base", "setfit-base"})
    # Availability is independent of activation. Never publish the old reduced
    # package just because both optional inference gates happen to be disabled.
    for engine in ("horizon", "semantic"):
        service = "neural" if engine == "horizon" else "semantic"
        if service not in containers:
            raise RuntimeError("Full offline package requires " + engine + " worker/model even when disabled")
    envs = {n: dict(v.split("=", 1) for v in c["Config"]["Env"] if "=" in v) for n, c in containers.items()}
    result.append({"engine": "llm", "required": False, "included": False,
                   "reason": "External LLM is configured separately; never part of this distribution"})
    for engine in ("horizon", "semantic"):
        service = "neural" if engine == "horizon" else "semantic"
        variable = "MICE_HORIZON_MODEL_PATH" if engine == "horizon" else "EMBEDDING_CACHE_DIR"
        default = "/opt/horizon" if engine == "horizon" else "/opt/embedding-models"
        target = envs.get(service, {}).get(variable, default)
        paths = []
        for mount in containers[service]["Mounts"]:
            if target == mount["Destination"] or target.startswith(mount["Destination"] + "/"):
                folder = Path(mount["Source"]) / target.removeprefix(mount["Destination"]).lstrip("/")
                paths += [str(p) for p in folder.rglob("*") if p.is_file() and p.stat().st_size]
        for image in verification["inventories"]:
            if containers[service].get("ReleaseTag") in image["tags"]:
                paths += [p for p in image["files"] if p.startswith(target.lstrip("/") + "/")]
                wanted = {"fastembed", "onnxruntime", "tokenizers"} if engine == "semantic" else {"torch", "transformers", "tokenizers"}
                packages = [p.split("/")[-2] for p in image["files"] if p.endswith(".dist-info/METADATA")
                            and p.split("/")[-2].split("-")[0] in wanted]
                if {p.split("-")[0] for p in packages} != wanted:
                    raise RuntimeError("Required dependency distribution metadata missing: " + service)
                for package in packages:
                    if not any(p.endswith("/" + package + "/METADATA") for p in image["files"]):
                        raise RuntimeError("Required dependency metadata absent from " + service + ": " + package)
        if not any(p.endswith((".safetensors", ".onnx", "pytorch_model.bin")) for p in paths):
            raise RuntimeError("Required " + engine + " weights missing at deployed model location")
        model = next(m for m in detector_plan["models"] if m["engine"] == engine)
        result.append({k: v for k, v in model.items() if k != "source"})
    if "ocr-parser" in containers:
        tag = containers["ocr-parser"]["ReleaseTag"]
        files = set().union(*(i["files"] for i in verification["inventories"] if tag in i["tags"]))
        backend = envs["ocr-parser"].get("OCR_BACKEND", "rapidocr")
        if backend == "rapidocr":
            needed = ("cyrillic_PP-OCRv5_rec_mobile.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx")
            if not all(any(p.endswith("/rapidocr/models/" + n) for p in files) for n in needed) or not any("/rapidocr/models/" in p and "_det_" in p and p.endswith(".onnx") for p in files):
                raise RuntimeError("Required RapidOCR detector/recognizer/classifier weights missing in release image")
            weights = sorted(p for p in files if "/rapidocr/models/" in p and p.endswith(".onnx"))
        elif backend == "paddleocr":
            weights = sorted(p for p in files if p.startswith("opt/ocr-models/") and p.endswith((".pdmodel", ".pdiparams")))
            if len(weights) < 6:
                raise RuntimeError("Required PaddleOCR weights missing")
        else:
            raise RuntimeError("Unsupported deployed OCR backend for offline presence validation: " + backend)
        result.append({"engine": backend, "required": True, "storage": "image", "files": weights})
    return result


def validate_compose(stage):
    env = os.environ.copy()
    env.update({k: "offline-validation-placeholder" for k in set(SECRETS.values())})
    run(["docker", "compose", "--project-directory", str(stage), "--env-file", "/dev/null", "-p",
         "mice-offline-validation", "-f", str(stage / "compose.offline.json"), "config", "--quiet"], env=env)


def checksums(stage):
    entries = {p.relative_to(stage).as_posix(): sha(p) for p in sorted(stage.rglob("*"))
               if p.is_file() and p.name != "SHA256SUMS"}
    (stage / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in entries.items()))
    return entries


def export_artifacts(stage, containers, data):
    """Stream verified weights outside the memory-limited web process."""
    for model in data["models"]:
        script = '''import os,sys,base64
os.environ.setdefault("DJANGO_SETTINGS_MODULE","mice.settings")
import django; django.setup()
from django.db import connection,transaction
with transaction.atomic():
 with connection.cursor() as c:
  c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
  c.execute("SELECT encode(sha256(artifact),'hex'),octet_length(artifact) FROM ml_models WHERE id=%s",[sys.argv[1]])
  digest,size=c.fetchone()
  if digest != sys.argv[2]: raise RuntimeError("Model changed during export")
  for offset in range(0,size,786432):
   c.execute("SELECT substring(artifact FROM %s FOR 786432) FROM ml_models WHERE id=%s",[offset+1,sys.argv[1]])
   sys.stdout.buffer.write(base64.b64encode(bytes(c.fetchone()[0])))
'''
        encoded = stage / (model["sha256"] + ".b64")
        with encoded.open("wb") as stream:
            run(["docker", "exec", containers["web"]["Id"], "python", "-c", script,
                 str(model["id"]), model["sha256"]], stdout=stream)
        binary = stage / (model["sha256"] + ".weights")
        with encoded.open("rb") as src, binary.open("wb") as dst:
            for block in iter(lambda: src.read(1048576), b""):
                dst.write(base64.b64decode(block, validate=True))
        if sha(binary) != model["sha256"] or binary.stat().st_size != model["size"]:
            raise RuntimeError("Model checksum/size mismatch: " + model["sha256"])
        if model["engine"] != "tfidf":
            with zipfile.ZipFile(binary) as archive:
                names = archive.namelist()
                if archive.testzip() or any(n.startswith("/") or ".." in n.split("/") or
                    not (n == "manifest.json" or n.startswith("model/")) for n in names):
                    raise RuntimeError("Unsafe/corrupt model archive")
                if not any(n.endswith((".safetensors", "pytorch_model.bin")) for n in names):
                    raise RuntimeError("Missing neural weights")
        destination = stage / "models" / "database" / (model["sha256"] + ".weights")
        destination.parent.mkdir(parents=True, exist_ok=True)
        binary.replace(destination)
        model["file"] = destination.relative_to(stage).as_posix()
    by_id = {m["id"]: m for m in data["models"]}
    with (stage / "config.json").open("w") as stream:
        stream.write("[")
        for index, obj in enumerate(data["fixture"]):
            if index:
                stream.write(",")
            if obj["model"] == "records.mlmodel":
                model = by_id[obj["pk"]]
                obj["fields"]["artifact"] = ""
                json.dump(obj, stream, ensure_ascii=False)
            else:
                json.dump(obj, stream, ensure_ascii=False)
        stream.write("]")
    for path in stage.glob("*.b64"):
        path.unlink()


def build(project=None, output=None, image_plan=None):
    output = Path(output or ROOT / "dist").resolve()
    output.mkdir(parents=True, exist_ok=True)
    lockpath = output / ".mice-offline-builder.lock"
    if lockpath.is_symlink():
        raise RuntimeError("Unsafe builder lock")
    with lockpath.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for previous in output.glob(".mice-offline-work-*"):
            marker = previous / ".builder-owned"
            if previous.is_dir() and not previous.is_symlink() and marker.is_file() and marker.read_text() == "mice-offline-v2":
                shutil.rmtree(previous)
        with tempfile.TemporaryDirectory(prefix=".mice-offline-work-", dir=output) as work:
            (Path(work) / ".builder-owned").write_text("mice-offline-v2")
            stage = Path(work) / NAME
            stage.mkdir()
            project, containers = discover(project)
            before = snapshot(containers)
            source, compose = configuration(project, containers)
            print(f"Discovered {project}: {len(containers)} services; source {source}", flush=True)
            from local_detectors import preflight, stage_neural_bases
            semantic_cache = ROOT / "dist/semantic-preparation"
            detector_plan = preflight(source, containers, semantic_cache)
            # Native Compose service, even if production did not start its profile.
            release_containers = copy.deepcopy(containers)
            semantic = compose["services"].get("semantic")
            if not semantic:
                raise RuntimeError("Working Compose does not define the native semantic worker")
            synthetic = copy.deepcopy(containers["web"])
            synthetic["Mounts"] = [m for m in synthetic["Mounts"] if m["Destination"] in
                                    {"/mice-metrics", "/run/mice-resource-probe.sh"}]
            synthetic["Config"]["Env"] = [k + "=" + str(v or "") for k, v in semantic["environment"].items()]
            synthetic["Config"]["Env"] += ["EMBEDDING_CACHE_DIR=/opt/embedding-models"]
            release_containers["semantic"] = synthetic
            semantic["environment"]["EMBEDDING_CACHE_DIR"] = "/opt/embedding-models"
            semantic["environment"]["EMBEDDING_OFFLINE"] = "true"
            horizon = next(m for m in detector_plan["models"] if m["engine"] == "horizon")
            model_identity = hashlib.sha256(json.dumps(horizon["files"], sort_keys=True).encode()).hexdigest()
            cached_horizon = output / "cache/models" / model_identity
            cached_horizon.mkdir(parents=True, exist_ok=True)
            for name, digest in horizon["files"].items():
                target = cached_horizon / name
                if not target.is_file() or sha(target) != digest:
                    shutil.copy2(Path(horizon["source"]) / name, target)
                if sha(target) != digest:
                    raise RuntimeError("Horizon changed during copying: " + name)
            base_mounts = stage_neural_bases(detector_plan["models"], stage)
            for service_name, c in release_containers.items():
                for mount in c["Mounts"]:
                    if mount["Destination"] == "/opt/horizon":
                        mount["Source"] = str(cached_horizon)
                if service_name in {"neural", "neural-training"}:
                    c["Mounts"] = [m for m in c["Mounts"] if m["Destination"] not in
                                   {"/opt/neural-models", "/opt/neural-models/rubert", "/opt/neural-models/setfit"}]
                    c["Mounts"].extend(copy.deepcopy(base_mounts))
                    for key, path in (("ML_RUBERT_BASE_PATH", "/opt/neural-models/rubert"),
                                      ("ML_SETFIT_BASE_PATH", "/opt/neural-models/setfit")):
                        c["Config"]["Env"] = [v for v in c["Config"]["Env"] if not v.startswith(key + "=")]
                        c["Config"]["Env"].append(key + "=" + path)
                        compose["services"][service_name].setdefault("environment", {})[key] = path
            if not any(m["Destination"] == "/opt/horizon" for m in release_containers["neural"]["Mounts"]):
                release_containers["neural"]["Mounts"].append({"Type": "bind", "Source": str(cached_horizon),
                                                               "Destination": "/opt/horizon", "RW": False})
            from release_images import prepare_release
            selected, substitutions, source_hash = prepare_release(source, release_containers, work, semantic_cache)
            if image_plan:
                selected, extra = select_export_images(selected, image_plan)
                substitutions += extra
            preflight_images(selected)
            script = (ROOT / "offline/export_config.py").read_text()
            wrapper = ('import os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","mice.settings"); '
                       'import django; django.setup(); exec(' + repr(script) + ')')
            data = query(["docker", "exec", containers["web"]["Id"], "python", "-c", wrapper])
            export_artifacts(stage, containers, data)
            print(f"Read-only snapshot: {len(data['fixture'])} objects; {len(data['models'])} inference models", flush=True)
            images, mounts = convert_compose(compose, selected, stage)
            (stage / "compose.offline.json").write_text(json.dumps(compose, indent=2))
            for name in ("install.sh", "start.sh", "stop.sh", "verify.sh", "common.sh", "restore_config.py", "README.md"):
                shutil.copy2(ROOT / "offline" / name, stage / name)
                if name.endswith(".sh"):
                    (stage / name).chmod(0o755)
            print(f"Saving {len(images)} pinned release images", flush=True)
            run(["docker", "save", "-o", str(stage / "images.tar"), *sorted({v['tag'] for v in images.values()})])
            verification = audit_images(stage / "images.tar", images)
            model_manifest = required_models(selected, data, verification, stage, detector_plan)
            verification.pop("inventories")
            if snapshot(discover(project)[1]) != before:
                raise RuntimeError("Deployment changed during export; retry for consistent snapshot")
            manifest = {"format": 2, "project": project, "images": images, "models": model_manifest,
                        "mounts": mounts, "verification": verification, "database_read_only": True,
                        "image_substitutions": substitutions, "source_sha256": source_hash}
            (stage / "manifest.json").write_text(json.dumps(manifest, indent=2))
            sums = checksums(stage)
            temporary = Path(work) / "bundle.tar.gz"
            with tarfile.open(temporary, "w:gz", compresslevel=1) as archive:
                archive.add(stage, arcname=NAME)
            with tarfile.open(temporary, "r:gz") as archive:
                seen = set()
                for member in archive:
                    if not member.isfile():
                        continue
                    relative = str(PurePosixPath(member.name).relative_to(NAME))
                    if relative == "SHA256SUMS":
                        continue
                    with archive.extractfile(member) as stream:
                        digest = stream_sha(stream)
                    if digest != sums[relative] or relative in seen:
                        raise RuntimeError("Final archive verification failed: " + relative)
                    seen.add(relative)
                if seen != set(sums):
                    raise RuntimeError("Incomplete final archive")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            archive = output / f"{NAME}.tar.gz"
            digest = sha(temporary)
            if archive.exists():
                previous = output / f"{NAME}.previous-{stamp}-{os.getpid()}.tar.gz"
                os.link(archive, previous)
                old_sum = archive.with_name(archive.name + ".sha256")
                if old_sum.exists():
                    previous.with_name(previous.name + ".sha256").write_text(sha(previous) + "  " + previous.name + "\n")
            os.replace(temporary, archive)
            archive.with_name(archive.name + ".sha256").write_text(digest + "  " + archive.name + "\n")
            (output / "last-release-manifest.json").write_text(json.dumps(manifest, indent=2))
            print(json.dumps({"archive": str(archive), "bytes": archive.stat().st_size,
                              "sha256": digest, "verification": verification}, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=os.environ.get("MICE_COMPOSE_PROJECT"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--image-plan", type=Path, help="Reviewed JSON service -> {from,to,reason}; offline bundle only")
    args = parser.parse_args()
    try:
        build(args.project, args.output, json.loads(args.image_plan.read_text()) if args.image_plan else None)
    except (RuntimeError, OSError, ValueError, KeyError, tarfile.TarError) as exc:
        print(f"OFFLINE BUILD FAILED: {exc}. No new distribution published; previous archives preserved.", file=sys.stderr)
        sys.exit(1)