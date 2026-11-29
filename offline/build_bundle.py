"""Build a portable bundle from explicitly selected, existing local images/assets."""
import hashlib
import os
import tempfile
from datetime import datetime, timezone
import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / "dist" / "MICE-offline-linux-amd64"
ARCHIVE = ROOT / "dist" / "MICE-offline-linux-amd64.tar.gz"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(8 * 1024**2), b""):
            h.update(block)
    return h.hexdigest()


def prepare_stage():
    """Only clean the fixed builder staging folder, never Docker volumes or user files."""
    STAGE.parent.mkdir(parents=True, exist_ok=True)
    if STAGE.is_symlink() or (STAGE.exists() and not STAGE.is_dir()):
        raise RuntimeError(f"Unsafe staging path: {STAGE}")
    if STAGE.exists():
        # This location is dedicated exclusively to generated output.
        # Refuse to delete a directory that does not resemble our build staging.
        known = {"install.sh", "build_bundle.py", "config.json", "manifest.json",
                 "compose.offline.json", "images.tar", "SHA256SUMS", "models",
                 "README.md", "restore_config.py", "native_resource_probe.sh",
                 "start.sh", "stop.sh", "verify.sh", "common.sh"}
        unexpected = {p.name for p in STAGE.iterdir()} - known
        if unexpected:
            raise RuntimeError(f"Refusing to remove unexpected staging files: {sorted(unexpected)}")
        print(f"Removing previous temporary staging directory: {STAGE}", flush=True)
        shutil.rmtree(STAGE)
    STAGE.mkdir()


def publish_archive(temp_archive):
    """Replace the public bundle only after a fully successful build."""
    current_checksum = ARCHIVE.with_name(ARCHIVE.name + ".sha256")
    if ARCHIVE.exists():
        suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        previous = ARCHIVE.with_name(f"MICE-offline-linux-amd64.previous-{suffix}.tar.gz")
        if previous.exists():
            raise FileExistsError(previous)
        ARCHIVE.rename(previous)
        if current_checksum.exists():
            current_checksum.rename(previous.with_name(previous.name + ".sha256"))
        print(f"Previous archive preserved: {previous}", flush=True)
    os.replace(temp_archive, ARCHIVE)
    current_checksum.write_text(sha(ARCHIVE) + "  " + ARCHIVE.name + "\\n")


def build():
    prepare_stage()
    for p in (ROOT / "offline").glob("*.sh"):
        shutil.copy2(p, STAGE / p.name)
        (STAGE / p.name).chmod(0o755)
    shutil.copy2(ROOT / "offline/restore_config.py", STAGE)
    shutil.copy2(ROOT / "offline/README.md", STAGE)
    shutil.copy2(ROOT / "scripts/native_resource_probe.sh", STAGE)
    script = (ROOT / "offline/export_config.py").read_text()
    wrapper = 'import os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","mice.settings"); import django; django.setup(); exec(' + repr(script) + ')'
    with (STAGE / "config.json").open("w") as output:
        run("docker", "exec", "mice-web-1", "python", "-c", wrapper, stdout=output)
    json.loads((STAGE / "config.json").read_text())
    compose = json.loads(subprocess.check_output(
        ["docker", "compose", "-f", str(ROOT / "compose.yaml"), "--profile", "*", "config", "--format", "json", "--no-interpolate"], cwd=ROOT))
    enabled = {"db", "rabbitmq", "migrate", "parser", "ocr-parser", "converter", "web", "frontend",
               "publisher", "beat", "ingestion", "analysis", "extraction", "ocr", "detection", "policy",
               "notifications", "maintenance", "neural", "ml", "training", "ocr-surya"}
    compose.pop("name", None)
    compose["services"] = {k: v for k, v in compose["services"].items() if k in enabled}
    images = {}
    for name, service in compose["services"].items():
        service.pop("build", None)
        service.pop("profiles", None)
        service["pull_policy"] = "never"
        service["platform"] = "linux/amd64"
        original = service["image"]
        if original == "mice-training:latest":
            original = "horizon-pr39-training:validation"
        identity = json.loads(subprocess.check_output(["docker", "image", "inspect", original]))[0]
        assert identity["Architecture"] == "amd64"
        tag = "mice-offline/" + name + ":" + identity["Id"][7:19]
        run("docker", "tag", identity["Id"], tag)
        images[tag] = identity["Id"]
        service["image"] = tag
        service.pop("ports", None)
        if name == "frontend":
            service["ports"] = ["127.0.0.1:18080:8080"]
        env = service.get("environment", {})
        for key, value in list(env.items()):
            if key in {"DJANGO_SECRET_KEY", "MICE_DB_PASSWORD", "ADMIN_PASSWORD", "MICE_RABBIT_PASSWORD", "POSTGRES_PASSWORD", "RABBITMQ_DEFAULT_PASS"}:
                source = {"POSTGRES_PASSWORD": "MICE_DB_PASSWORD", "RABBITMQ_DEFAULT_PASS": "MICE_RABBIT_PASSWORD"}.get(key, key)
                env[key] = "${" + source + "}"
        env.update({"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1"})
        if name == "web":
            env["MICE_COOKIE_SECURE"] = "false"
        service["environment"] = env
        for volume in service.get("volumes", []):
            if volume["target"] == "/opt/neural-models":
                volume.clear()
                volume.update({"type": "bind", "source": "./models/neural", "target": "/opt/neural-models", "read_only": True})
            if volume["type"] == "bind":
                volume["source"] = "./models/horizon" if volume["target"] == "/opt/horizon" else "./models/neural"
        if name == "migrate":
            service.setdefault("volumes", []).append({"type": "bind", "source": ".", "target": "/bundle", "read_only": True})
    compose["configs"]["resource-probe"]["file"] = "./native_resource_probe.sh"
    compose.setdefault("networks", {})["default"] = {"internal": True}
    for net in compose["networks"].values():
        net.pop("name", None)
        net["internal"] = True
    # Docker does not publish ports on an internal-only network. Only nginx
    # joins this edge network; application workers remain without egress.
    compose["networks"]["edge"] = {"internal": False}
    compose["services"]["frontend"]["networks"] = {"default": None, "edge": None}
    for volume in compose["volumes"].values():
        if volume:
            volume.pop("name", None)
    (STAGE / "compose.offline.json").write_text(json.dumps(compose, indent=2))
    for name, source in {"horizon": "/home/user/horizon-pr39-assets/checkpoint",
                         "neural/rubert": "/home/user/Mice-ml-models/rubert",
                         "neural/setfit": "/home/user/Mice-ml-models/setfit"}.items():
        shutil.copytree(source, STAGE / "models" / name, symlinks=False,
                        ignore=shutil.ignore_patterns(".git", ".cache", "__pycache__", "training.json", "training", "eval"))
    for name in ("rubert", "setfit"):
        with zipfile.ZipFile(STAGE / f"models/neural/{name}/pack-ru2-financial-plans/model.zip") as archive:
            for member in archive.namelist():
                if member.startswith("model/") and not member.endswith("/"):
                    relative = Path(member).relative_to("model")
                    if ".." in relative.parts:
                        raise ValueError("Unsafe model member")
                    target = STAGE / f"models/neural/base-{name}" / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(member))
    (STAGE / "manifest.json").write_text(json.dumps({"images": images, "engine": "29.6.1", "compose": "5.3.0"}, indent=2))
    run("docker", "save", "-o", str(STAGE / "images.tar"), *images)
    with (STAGE / "SHA256SUMS").open("w") as f:
        for path in sorted(STAGE.rglob("*")):
            if path.is_file() and path.name != "SHA256SUMS":
                f.write(sha(path) + "  " + str(path.relative_to(STAGE)) + "\n")
    # Build into a temporary archive, leaving the previous good release untouched
    # if model discovery, Docker export or archive compression fails.
    with tempfile.NamedTemporaryFile(prefix=".mice-offline-", suffix=".tar.gz",
                                     dir=ARCHIVE.parent, delete=False) as output:
        temp_archive = Path(output.name)
    try:
        with tarfile.open(temp_archive, "w:gz", compresslevel=1) as tar:
            tar.add(STAGE, arcname=STAGE.name,
                    filter=lambda member: None if Path(member.name).name == ".env" else member)
        publish_archive(temp_archive)
    finally:
        temp_archive.unlink(missing_ok=True)
    print(ARCHIVE, ARCHIVE.stat().st_size, sha(ARCHIVE), flush=True)


if __name__ == "__main__":
    build()