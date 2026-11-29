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
    return {n: [c["Id"], c["Image"], c["State"]["StartedAt"], c["Mounts"]] for n, c in containers.items()}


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
        raise RuntimeError("Deployed images unavailable to Docker image inspect/save: " + details +
                           ". Running container filesystems are not replacement images. Restore exact image archives separately; no tag substitution/build/pull attempted")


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
    compose["services"] = {n: s for n, s in compose["services"].items() if n in containers}
    if set(compose["services"]) != set(containers):
        raise RuntimeError("Container services differ from deployment Compose")
    return source, compose


def safe_environment(current):
    result = {}
    for key, value in current.items():
        if key in SECRETS:
            result[key] = "${" + SECRETS[key] + "}"
        elif key == "MICE_BROKER_URL":
            result[key] = "amqp://mice:${MICE_RABBIT_PASSWORD}@rabbitmq:5672/mice"
        elif re.search(r"password|secret|token|credential|api.?key", key, re.I):
            raise RuntimeError("Unapproved credential key: " + key)
        else:
            if "://" in value and not re.fullmatch(r"http://(parser|ocr-parser|converter|rabbitmq|semantic):[0-9]+", value):
                raise RuntimeError("External endpoint needs offline configuration: " + key)
            result[key] = value.replace("$", "$$")
    result.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", WANDB_DISABLED="true")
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
        service.update(image=c["Image"], pull_policy="never", platform="linux/amd64")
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
    forbidden = re.compile(r"(^|/)(\.env(?:\.[^/]*)?|id_rsa|id_ed25519|datasets?|attachments?|"
                           r"incidents?|maildir|benchmark[^/]*|results[^/]*|training\.json|trainer_state\.json)(/|$)|\.(eml|msg|mbox)$", re.I)
    with tarfile.open(path, "r:*") as archive:
        members = set(archive.getnames())
        # Docker's containerd store can identify an image by OCI manifest digest,
        # rather than the legacy configuration digest. Verify those blobs too.
        expected_configs = set()
        for identity in expected:
            blob = "blobs/sha256/" + identity.removeprefix("sha256:")
            if blob in members:
                raw = archive.extractfile(blob).read()
                if "sha256:" + hashlib.sha256(raw).hexdigest() != identity:
                    raise RuntimeError("OCI image identity mismatch")
                metadata = json.loads(raw)
                expected_configs.add(metadata.get("config", {}).get("digest", identity))
            else:
                expected_configs.add(identity)
        manifests = json.load(archive.extractfile("manifest.json"))
        found, checked = set(), {}
        for entry in manifests:
            config_data = archive.extractfile(entry["Config"]).read()
            identity = "sha256:" + hashlib.sha256(config_data).hexdigest()
            found.add(identity)
            config = json.loads(config_data)
            diffs = config.get("rootfs", {}).get("diff_ids", [])
            if len(entry["Layers"]) != len(diffs):
                raise RuntimeError("Image layer count mismatch: " + identity)
            for layer, diff in zip(entry["Layers"], diffs):
                if layer in checked:
                    if checked[layer] != diff:
                        raise RuntimeError("Inconsistent shared layer digest")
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
                checked[layer] = digest
        if found != expected_configs:
            raise RuntimeError("Docker save identities differ from deployed images")
    return {"images": len(found), "layers": len(checked), "privacy_audit": "passed"}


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
        binary.unlink()
    by_id = {m["id"]: m for m in data["models"]}
    with (stage / "config.json").open("w") as stream:
        stream.write("[")
        for index, obj in enumerate(data["fixture"]):
            if index:
                stream.write(",")
            if obj["model"] == "records.mlmodel":
                model = by_id[obj["pk"]]
                obj["fields"]["artifact"] = "OFFLINE_BINARY_PLACEHOLDER"
                prefix, suffix = json.dumps(obj, ensure_ascii=False).split("OFFLINE_BINARY_PLACEHOLDER")
                stream.write(prefix)
                with (stage / (model["sha256"] + ".b64")).open() as src:
                    shutil.copyfileobj(src, stream)
                stream.write(suffix)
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
        with tempfile.TemporaryDirectory(prefix=".mice-offline-work-", dir=output) as work:
            stage = Path(work) / NAME
            stage.mkdir()
            project, containers = discover(project)
            before = snapshot(containers)
            selected, substitutions = select_export_images(containers, image_plan)
            preflight_images(selected)
            source, compose = configuration(project, containers)
            print(f"Discovered {project}: {len(containers)} services; source {source}", flush=True)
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
            validate_compose(stage)
            print(f"Saving {len(images)} existing image IDs; no tagging/build/pull", flush=True)
            run(["docker", "save", "-o", str(stage / "images.tar"), *sorted(images)])
            verification = audit_images(stage / "images.tar", images)
            if snapshot(discover(project)[1]) != before:
                raise RuntimeError("Deployment changed during export; retry for consistent snapshot")
            manifest = {"format": 2, "project": project, "images": images, "models": data["models"],
                        "mounts": mounts, "verification": verification, "database_read_only": True,
                        "image_substitutions": substitutions}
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
            archive = output / f"{NAME}-{stamp}-{os.getpid()}.tar.gz"
            digest = sha(temporary)
            os.replace(temporary, archive)
            archive.with_name(archive.name + ".sha256").write_text(digest + "  " + archive.name + "\n")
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