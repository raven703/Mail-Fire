#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export MICE_UPDATE_SCRIPT_PATH="${BASH_SOURCE[0]}"
exec python3 /dev/fd/3 "$@" 3<<'PY'
import argparse
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

COMPONENTS = ("runtime", "nginx", "parser", "ocr", "surya", "semantic", "neural", "training")
PROTECTED = {"db", "rabbitmq", "converter", "workspace-cache"}
DETECTOR_ENV = ("MICE_SEMANTIC_INFERENCE_ENABLED", "MICE_HORIZON_INFERENCE_ENABLED",
                "MICE_ML_INFERENCE_ENABLED", "MICE_LLM_INFERENCE_ENABLED",
                "MICE_SEMANTIC_AUTO_INDEX")
ID = re.compile(r"sha256:[0-9a-f]{64}")
REV = re.compile(r"[0-9a-f]{12}")
FILES = {"manifest.json", "images.tar"}
THREAT_SEED = "rubert-threat.zip"
THREAT_SPEC = "scripts/threat_release.json"
OPTIONAL_FILES = {"workspace-cache.tar", "workspace-cache.json", "compose.yaml", THREAT_SEED}
PROTECTED_IMAGE_ENV = {"db": "MICE_DB_IMAGE", "rabbitmq": "MICE_RABBITMQ_IMAGE",
                       "converter": "MICE_CONVERTER_IMAGE"}
PAYLOAD_NAME = "update.tar.gz"
# Fixed, non-configurable allowlist. No local settings, application data,
# arbitrary paths, Git metadata or host-specific files enter an update.
TOOL_FILES = {
    "update.sh", "install.sh", "install-deployment.sh", "transfer-install",
    "prepare-update.sh", "export.sh", "export-deployment.sh",
    "scripts/deployment_bundle.py", "scripts/deployment_database.py",
    "scripts/apply_import_update.py", "scripts/apply_performance.py", "scripts/native_resource_probe.sh", "apply-performance.sh", "VERSION",
    "monitor-performance.sh", "scripts/monitor_performance.py",
}
PRE_THREAT_TOOL_FILES = TOOL_FILES
TOOL_FILES = TOOL_FILES | {THREAT_SPEC}
PRE_MONITOR_TOOL_FILES = PRE_THREAT_TOOL_FILES - {"monitor-performance.sh", "scripts/monitor_performance.py"}
PREVIOUS_TOOL_FILES = PRE_MONITOR_TOOL_FILES - {"scripts/native_resource_probe.sh"}
OLDER_TOOL_FILES = PREVIOUS_TOOL_FILES - {"apply-performance.sh"}
LEGACY_TOOL_FILES = OLDER_TOOL_FILES - {"scripts/apply_performance.py"}
TOOL_LIMIT = 16 * 1024 * 1024
RELEASE_VERSION = re.compile(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]+")
FULL_REV = re.compile(r"[0-9a-f]{40}")

# Host-side release tools do not change the already built application images.
# Keep runtime scripts such as scripts/native_resource_probe.sh out of this list.
RELEASE_FILES = {
    "VERSION", "AGENTS.md", "README.md", "compose.yaml", "build.sh", "deploy.sh", "clean-images.sh",
    "prepare-update.sh", "update.sh", "export.sh", "export-deployment.sh",
    "install.sh", "install-deployment.sh", "transfer-install",
    "scripts/build_offline_images.py", "scripts/deployment_bundle.py",
    "scripts/deployment_database.py", THREAT_SPEC, "scripts/apply_import_update.py",
    "scripts/recover_offline_seed.py", "scripts/apply_performance.py", "apply-performance.sh",
    "monitor-performance.sh", "scripts/monitor_performance.py", ".github/workflows/code-checks.yml",
}
BUILD_PREFIX = "main-build-"

def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)

def capture(*args):
    return subprocess.check_output([str(x) for x in args], text=True).strip()

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def inspect(tag):
    return json.loads(capture("docker", "image", "inspect", tag))[0]

def check_rows(rows, *, complete=True):
    if not isinstance(rows, list):
        raise ValueError("Манифест должен содержать список прикладных образов")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Некорректная запись манифеста")
        c = row.get("component")
        tag = row.get("tag")
        image_id = row.get("id")
        if (c not in COMPONENTS or c in result or not isinstance(tag, str) or
                not re.fullmatch("mice-" + c + ":[0-9a-f]{12}", tag)
                or not isinstance(image_id, str) or not ID.fullmatch(image_id)):
            raise ValueError("Некорректный образ: " + str(tag))
        result[c] = {"component": c, "tag": tag, "id": row["id"]}
    missing = set(COMPONENTS) - result.keys()
    if complete and missing:
        raise ValueError("В манифесте отсутствуют образы " + ", ".join("mice-" + c for c in sorted(missing)))
    return result

def verify_image(row, accepted_ids=None):
    tag = row["tag"]
    try:
        info = inspect(tag)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"{tag}: Docker не смог прочитать локальный образ") from exc
    allowed = accepted_ids or {row["id"]}
    if info["Id"] not in allowed:
        raise ValueError(f"{tag}: получен ID {info['Id']}, ожидался " + " или ".join(sorted(allowed)))
    platform = f"{info.get('Os')}/{info.get('Architecture')}"
    if platform != "linux/amd64":
        raise ValueError(f"{tag}: платформа {platform}, требуется linux/amd64")
    depth = len(info["RootFS"]["Layers"])
    if depth > 100:
        raise ValueError(f"{tag}: {depth} слоёв, допустимо не более 100")
    labels = info["Config"].get("Labels") or {}
    component = labels.get("mice.component")
    if component != row["component"]:
        raise ValueError(f"{tag}: метка компонента {component!r}, ожидалась {row['component']}")
    revision = labels.get("org.opencontainers.image.revision", "")
    if not revision.startswith(tag.rsplit(":", 1)[1]):
        raise ValueError(f"{tag}: ревизия образа {revision!r} не соответствует тегу")

def archive_tag(tag):
    for prefix in ("docker.io/library/", "docker.io/"):
        if tag.startswith(prefix):
            return tag[len(prefix):]
    return tag

def blob_path(image_id):
    return "blobs/" + image_id.replace(":", "/")

def archive_member(archive, name, image):
    try:
        member = archive.getmember(name)
    except KeyError:
        raise ValueError(f"{image}: файл {name} отсутствует в images.tar") from None
    if not member.isfile():
        raise ValueError(f"{image}: {name} не является обычным файлом")
    return member

def oci_image_ids(archive, reference, tag, config, layers):
    """Resolve a tagged manifest or nested multi-platform index to the saved amd64 image.

    Docker save may keep a registry's multi-platform index even when only
    the selected platform's blobs exist in the archive. Verify every
    descriptor on the selected path; never accept an unrelated platform,
    attestation, or a leaf with a different config/layer list.
    """
    visits = 0

    def visit(entry, ancestors=(), *, required=False):
        nonlocal visits
        visits += 1
        if visits > 1024 or len(ancestors) >= 8:
            raise ValueError(f"{tag}: превышен предел вложенности или размера OCI-индекса")
        if not isinstance(entry, dict):
            raise ValueError(f"{tag}: некорректная запись OCI")
        image_id = entry.get("digest")
        if not isinstance(image_id, str) or not ID.fullmatch(image_id) or image_id in ancestors:
            raise ValueError(f"{tag}: некорректный digest OCI {image_id}")
        platform = entry.get("platform") or {}
        annotations = entry.get("annotations") or {}
        if not isinstance(platform, dict) or not isinstance(annotations, dict):
            raise ValueError(f"{tag}: некорректная платформа или аннотации OCI")
        if (platform.get("os") not in (None, "linux")
                or platform.get("architecture") not in (None, "amd64")
                or annotations.get("vnd.docker.reference.type") == "attestation-manifest"):
            if required:
                raise ValueError(f"{tag}: OCI не соответствует платформе linux/amd64")
            return []
        name = blob_path(image_id)
        try:
            archive.getmember(name)
        except KeyError:
            if required:
                raise ValueError(f"{tag}: файл {name} отсутствует в images.tar") from None
            # A saved registry index can reference other, unsaved variants.
            # A missing leaf cannot authorize any identity.
            return []
        member = archive_member(archive, name, tag)
        if not 0 < member.size <= TOOL_LIMIT:
            raise ValueError(f"{tag}: недопустимый размер манифеста OCI {image_id}")
        raw = archive.extractfile(member).read()
        if "sha256:" + hashlib.sha256(raw).hexdigest() != image_id:
            raise ValueError(f"{tag}: не совпадает контрольная сумма манифеста OCI {image_id}")
        try:
            descriptor = json.loads(raw)
            if not isinstance(descriptor, dict):
                raise TypeError("descriptor")
            if "manifests" in descriptor:
                children = descriptor["manifests"]
                if not isinstance(children, list) or "config" in descriptor or "layers" in descriptor:
                    raise TypeError("index")
            else:
                children = None
                config_id = descriptor["config"]["digest"]
                parts = descriptor["layers"]
                if (not isinstance(config_id, str) or not ID.fullmatch(config_id)
                        or not isinstance(parts, list) or len(parts) > 100):
                    raise TypeError("manifest")
                layer_ids = [layer["digest"] for layer in parts]
                if not all(isinstance(digest, str) and ID.fullmatch(digest) for digest in layer_ids):
                    raise TypeError("layer digest")
                oci_layers = [blob_path(digest) for digest in layer_ids]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{tag}: повреждён манифест OCI {image_id}") from exc
        path = ancestors + (image_id,)
        if children is not None:
            matches = []
            for child in children:
                matches.extend(visit(child, path))
            return matches
        if config_id != config or oci_layers != layers:
            if required:
                if config_id != config:
                    raise ValueError(f"{tag}: OCI указывает конфигурацию {config_id}, Docker указывает {config}")
                raise ValueError(f"{tag}: порядок или состав слоёв OCI не совпадает с manifest.json")
            return []
        return [path]

    matches = visit(reference, required=True)
    leaves = {path[-1] for path in matches}
    if not leaves:
        raise ValueError(f"{tag}: в OCI-индексе нет сохранённого манифеста linux/amd64, соответствующего manifest.json")
    if len(leaves) != 1:
        raise ValueError(f"{tag}: неоднозначный OCI-индекс: несколько подходящих манифестов linux/amd64")
    return {image_id for path in matches for image_id in path}


def verify_saved(path, rows):
    expected = {r["tag"]: r["id"] for r in rows.values()}
    configs, layers, identities = {}, {}, {}
    with tarfile.open(str(path), "r:") as archive:
        manifest = json.load(archive.extractfile(archive_member(archive, "manifest.json", "images.tar")))
        for entry in manifest:
            tags = [archive_tag(t) for t in entry.get("RepoTags") or []]
            image = ", ".join(tags) or entry["Config"]
            paths = entry["Layers"]
            if len(paths) > 100:
                raise ValueError(f"{image}: {len(paths)} слоёв в images.tar, допустимо не более 100")
            config = archive.extractfile(archive_member(archive, entry["Config"], image)).read()
            config_id = "sha256:" + hashlib.sha256(config).hexdigest()
            try:
                metadata = json.loads(config)
                platform = f"{metadata['os']}/{metadata['architecture']}"
                diff_ids = metadata["rootfs"]["diff_ids"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{image}: некорректная конфигурация Docker в images.tar") from exc
            if platform != "linux/amd64":
                raise ValueError(f"{image}: платформа в images.tar {platform}, требуется linux/amd64")
            if not isinstance(diff_ids, list):
                raise ValueError(f"{image}: в конфигурации Docker отсутствует список слоёв")
            if len(paths) != len(diff_ids):
                raise ValueError(f"{image}: в images.tar {len(paths)} слоёв, в конфигурации {len(diff_ids)}")
            for layer in paths:
                archive_member(archive, layer, image)
            for tag in tags:
                if tag in configs:
                    raise ValueError(f"{tag}: тег повторяется в images.tar")
                configs[tag], layers[tag] = config_id, paths
                identities[tag] = {config_id}
        missing, extra = expected.keys() - configs.keys(), configs.keys() - expected.keys()
        if missing or extra:
            details = []
            if missing:
                details.append("отсутствуют " + ", ".join(sorted(missing)))
            if extra:
                details.append("лишние " + ", ".join(sorted(extra)))
            raise ValueError("Теги в images.tar: " + "; ".join(details))
        try:
            index = archive.extractfile("index.json")
        except KeyError:
            index = None
        if index is not None:
            # Containerd reports the digest of the OCI manifest, while classic
            # Docker reports the digest of the same image's config.
            described = set()
            for entry in json.load(index)["manifests"]:
                annotations = entry.get("annotations", {})
                tag = archive_tag(annotations.get("io.containerd.image.name")
                                  or annotations.get("org.opencontainers.image.ref.name", ""))
                if tag not in configs:
                    continue
                if tag in described:
                    raise ValueError("Некорректная запись OCI для " + tag)
                identities[tag].update(oci_image_ids(archive, entry, tag, configs[tag], layers[tag]))
                described.add(tag)
    for tag, image_id in expected.items():
        if image_id not in identities[tag]:
            observed = ", ".join(sorted(identities[tag]))
            raise ValueError(f"{tag}: манифест сборки ожидает {image_id}, в images.tar {observed}")
    return identities

def application_changes(*revisions):
    names = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", *revisions, "--"])
    return [name for name in os.fsdecode(names).split("\0") if name and name not in RELEASE_FILES
            and not (name.startswith("docs/") and name.endswith(".md"))
            and not re.fullmatch(r"scripts/test_[^/]+\.py", name)]

def select_build(head="HEAD"):
    history = capture("git", "rev-list", "--first-parent", head).splitlines()
    head = history[0]
    dirty = application_changes(head)
    if dirty:
        raise ValueError("Есть незакоммиченные изменения прикладных файлов: "
                         + ", ".join(dirty[:5]) + ". Сначала синхронизируйте main и выполните ./build.sh.")

    candidates = {path.parent.name[len(BUILD_PREFIX):]: path
                  for path in Path(".ml-performance").glob(BUILD_PREFIX + "*/images.json")}
    rejected = None
    for revision in history:
        short = revision[:12]
        source = candidates.get(short)
        if source is None:
            continue
        marker = source.with_name("source-revision.txt")
        if not marker.is_file() or marker.read_text().strip() != revision:
            raise ValueError(f"{source}: ревизия сборки не подтверждена файлом source-revision.txt.")
        try:
            rows = check_rows(json.loads(source.read_text()), complete=False)
        except (ValueError, KeyError) as exc:
            raise ValueError(f"{source}: {exc}") from exc
        missing = set(COMPONENTS) - rows.keys()
        if missing:
            print(f"Пропущена неполная сборка {short}. Отсутствуют " + ", ".join(sorted(missing)), flush=True)
            continue
        changed = application_changes(revision, head)
        if changed:
            if rejected is None:
                rejected = (short, changed)
            continue
        return short, rows
    if rejected:
        short, changed = rejected
        raise ValueError(f"Сборка {short} устарела. Изменились прикладные файлы: "
                         + ", ".join(changed[:5]) + ". Выполните ./build.sh.")
    raise ValueError("Полная сборка в истории текущей ветки не найдена. Выполните ./build.sh.")

def package_tools(directory, revision, application_version):
    """Read published release tools, not local working-tree modifications."""
    for name in sorted(TOOL_FILES):
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        content = ((application_version + "\n").encode() if name == "VERSION"
                   else subprocess.check_output(["git", "show", revision + ":" + name]))
        if not content or len(content) > TOOL_LIMIT:
            raise ValueError(f"{name}: недопустимый размер служебного файла")
        target.write_bytes(content)
        target.chmod(0o755 if name.endswith(".sh") or name == "transfer-install" else 0o644)
    return {name: digest(directory / name) for name in sorted(TOOL_FILES)}


def prepare(output):
    tools_revision = capture("git", "rev-parse", "HEAD")
    rev, rows = select_build(tools_revision)
    version = capture("git", "show", rev + ":VERSION")
    release = capture("git", "show", tools_revision + ":VERSION")
    if not FULL_REV.fullmatch(tools_revision) or not all(
            RELEASE_VERSION.fullmatch(v) for v in (version, release)):
        raise ValueError("Некорректная версия выпуска")
    print(f"Выбрана сборка MICE {version} · ревизия {rev}; пакет {release}, скрипты {tools_revision[:12]}", flush=True)
    threat = Path("data/trained-models") / THREAT_SEED
    threat_spec = json.loads(capture("git", "show", tools_revision + ":" + THREAT_SPEC))
    if not threat.is_file() or threat.stat().st_size != threat_spec["size"] or digest(threat) != threat_spec["sha256"]:
        raise ValueError("Отсутствуют проверенные веса THREAT выпуска: " + str(threat))
    print("[1/5] Проверка образов", flush=True)
    for row in rows.values():
        verify_image(row)
    cache = resolved(compose()).get("services", {}).get("workspace-cache")
    if not cache or cache['image'] != 'redis:7.4.12-alpine3.22':
        raise ValueError('Штатный Redis отсутствует или версия образа не совпадает')
    cache_image = inspect(cache["image"])
    dest = Path(output or ("MICE-update-" + release + ".tar.gz")).resolve()
    if dest.exists():
        raise ValueError("Архив уже существует: " + str(dest))
    with tempfile.TemporaryDirectory(prefix=".mice-update-", dir=str(dest.parent)) as tmp:
        tmp = Path(tmp)
        images = tmp / "images.tar"
        print(f"[2/5] docker save · {len(rows)} образов", flush=True)
        run("docker", "save", "-o", images, *[r["tag"] for r in rows.values()])
        print("[3/5] Проверка images.tar и SHA-256 содержимого", flush=True)
        verify_saved(images, rows)
        for row in rows.values():
            verify_image(row)
        manifest = {"version": 5, "revision": rev, "images": list(rows.values()),
                    "threat_seed_sha256": threat_spec["sha256"],
                    "images_sha256": digest(images),
                    "application_version": version, "release_version": release,
                    "tools_revision": tools_revision,
                    "tools": package_tools(tmp, tools_revision, version)}
        # Ship the committed template, not the source host's resolved configuration.
        source = subprocess.check_output(["git", "show", tools_revision + ":compose.yaml"])
        if not 0 < len(source) <= TOOL_LIMIT:
            raise ValueError("Недопустимый размер compose.yaml")
        (tmp / "compose.yaml").write_bytes(source)
        manifest["compose_sha256"] = digest(tmp / "compose.yaml")
        optional = {"compose.yaml", THREAT_SEED}
        shutil.copyfile(threat, tmp / THREAT_SEED)
        if digest(tmp / THREAT_SEED) != threat_spec["sha256"]:
            raise ValueError("Артефакт THREAT изменился при упаковке")
        if cache_image:
            cache_tar = tmp / "workspace-cache.tar"
            run("docker", "save", "-o", cache_tar, cache["image"])
            # Fail on the preparation host, before transporting a broken package.
            verify_saved(cache_tar, {"cache": {"tag": cache["image"], "id": cache_image["Id"]}})
            manifest["workspace_cache"] = {"image": cache["image"], "id": cache_image["Id"],
                                           "sha256": digest(cache_tar)}
            optional.add("workspace-cache.tar")
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        payload = tmp / PAYLOAD_NAME
        part = tmp / "package.tar.gz"
        print("[4/5] Сжатие пакета обновления", flush=True)
        with tarfile.open(str(payload), "w:gz") as archive:
            for name in sorted(FILES | TOOL_FILES | optional):
                archive.add(str(tmp / name), arcname=name, recursive=False)
        # Reclaim the large uncompressed image archive before wrapping.
        images.unlink()
        # The inner payload is already compressed. Keep the familiar .tar.gz
        # transport format without spending CPU compressing it a second time.
        with tarfile.open(str(part), "w:gz", compresslevel=0) as archive:
            archive.add(str(tmp / "update.sh"), arcname="update.sh", recursive=False)
            archive.add(str(payload), arcname=PAYLOAD_NAME, recursive=False)
        print("[5/5] Расчёт SHA-256 пакета", flush=True)
        package_hash = digest(part)
        # Atomic publication without overwriting an existing archive.
        os.link(str(part), str(dest))
    print("Архив обновления: " + str(dest))
    print("SHA256: " + package_hash)
    print("Перенесите архив, распакуйте в отдельный подкаталог установки и запустите bash update.sh.")

def unpack(package, directory):
    seen = set()
    with tarfile.open(str(package), "r:gz") as archive:
        for member in archive:
            if member.name == PAYLOAD_NAME:
                raise ValueError("Это внешний архив. Распакуйте его в отдельный подкаталог установки и запустите bash update.sh.")
            if member.name not in FILES | TOOL_FILES | OPTIONAL_FILES or member.name in seen or not member.isfile():
                raise ValueError("Недопустимый файл в архиве: " + member.name)
            limit = 128 * 1024 * 1024 if member.name == THREAT_SEED else TOOL_LIMIT
            if member.name not in {"images.tar", "workspace-cache.tar"} and not 0 < member.size <= limit:
                raise ValueError("Недопустимый размер файла: " + member.name)
            seen.add(member.name)
            target = directory / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as target_file:
                shutil.copyfileobj(source, target_file, 1024 * 1024)
    if not FILES <= seen:
        raise ValueError("Неполный архив обновления")
    manifest = json.loads((directory / "manifest.json").read_text())
    cache = manifest.get("workspace_cache")
    expected_optional = set()
    if cache:
        if not isinstance(cache, dict) or not ID.fullmatch(cache.get("id", "")):
            raise ValueError("Некорректный манифест Redis")
        expected_optional.add("workspace-cache.tar")
        if cache.get("topology_sha256"):
            expected_optional.add("workspace-cache.json")
        for name, checksum in (("workspace-cache.tar", cache.get("sha256")),
                               ("workspace-cache.json", cache.get("topology_sha256"))):
            if name in expected_optional and (name not in seen or digest(directory / name) != checksum):
                raise ValueError("Повреждён файл Redis: " + name)
    if manifest.get("version") in (4, 5):
        expected_optional.add("compose.yaml")
        if "compose.yaml" not in seen or digest(directory / "compose.yaml") != manifest.get("compose_sha256"):
            raise ValueError("Отсутствует или повреждён compose.yaml")
        if not cache or "workspace-cache.json" in expected_optional:
            raise ValueError("Некорректный Redis в пакете с Compose")
    if manifest.get("version") == 5:
        expected_optional.add(THREAT_SEED)
        if THREAT_SEED not in seen or THREAT_SPEC not in seen:
            raise ValueError("В пакете отсутствуют веса THREAT или их описание")
        spec = json.loads((directory / THREAT_SPEC).read_text())
        seed = directory / THREAT_SEED
        if (seed.stat().st_size != spec.get("size") or digest(seed) != spec.get("sha256")
                or spec.get("sha256") != manifest.get("threat_seed_sha256")):
            raise ValueError("Повреждён артефакт THREAT")
    if seen & OPTIONAL_FILES != expected_optional:
        raise ValueError("Несогласованные файлы Compose/Redis/THREAT")
    seen -= expected_optional
    if not REV.fullmatch(manifest["revision"]):
        raise ValueError("Некорректная ревизия обновления")
    if manifest["version"] == 1:
        if seen != FILES:
            raise ValueError("Лишние файлы в пакете старого формата")
    elif manifest["version"] in (2, 3, 4, 5):
        if manifest['version'] == 3 and (not cache or 'workspace-cache.json' not in seen | expected_optional):
            raise ValueError('Неполный штатный Redis в пакете обновления')
        tools = manifest.get("tools")
        supported_tools = ((TOOL_FILES,) if manifest['version'] == 5 else
                           (TOOL_FILES, PRE_THREAT_TOOL_FILES, PRE_MONITOR_TOOL_FILES,
                            PREVIOUS_TOOL_FILES, OLDER_TOOL_FILES, LEGACY_TOOL_FILES))
        if not isinstance(tools, dict) or set(tools) not in supported_tools or seen != FILES | set(tools):
            raise ValueError("Неполный набор служебных скриптов")
        if not FULL_REV.fullmatch(manifest["tools_revision"]) or not all(
                RELEASE_VERSION.fullmatch(manifest[k]) for k in ("application_version", "release_version")):
            raise ValueError("Некорректная версия служебных скриптов")
        for name, expected in manifest["tools"].items():
            if digest(directory / name) != expected:
                raise ValueError("Не совпадает SHA-256 служебного файла: " + name)
        if (directory / "VERSION").read_text().strip() != manifest["application_version"]:
            raise ValueError("VERSION не соответствует версии прикладных образов")
    else:
        raise ValueError("Неподдерживаемый формат обновления")
    rows = check_rows(manifest["images"])
    if digest(directory / "images.tar") != manifest["images_sha256"]:
        raise ValueError("Повреждён images.tar")
    identities = verify_saved(directory / "images.tar", rows)
    if cache:
        verify_saved(directory / 'workspace-cache.tar', {'cache': {'tag': cache['image'], 'id': cache['id']}})
    return rows, identities


def tool_targets(directory):
    """Only verified paths may be installed; refuse symlinks and special files."""
    if not (directory / "update.sh").is_file():
        return []
    targets = sorted(name for name in TOOL_FILES if (directory / name).is_file())
    scripts = Path("scripts")
    if scripts.is_symlink() or (scripts.exists() and not scripts.is_dir()):
        raise ValueError("Небезопасный каталог служебных скриптов: scripts")
    for name in targets:
        target = Path(name)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError("Небезопасный путь служебного файла: " + name)
    return targets


def backup_tools(targets, backup):
    existing = []
    for name in targets:
        if Path(name).is_file():
            dest = backup / "release-tools" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(name, dest)
            existing.append(name)
    if targets:
        (backup / "release-tools.json").write_text(json.dumps(existing))
    return set(existing)


def replace_file(source, target, mode):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mice-tool-", dir=str(target.parent))
    os.close(fd)
    try:
        shutil.copyfile(source, temporary)
        os.chmod(temporary, mode)
        if os.geteuid() == 0 and target.exists():
            owner = target.stat()
            os.chown(temporary, owner.st_uid, owner.st_gid)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def publish_tools(directory, targets, backup, existing):
    if not targets:
        return
    if tool_targets(directory) != targets:
        raise ValueError("Изменились пути служебных файлов")
    print("Обновление служебных скриптов из проверенного пакета", flush=True)
    changed = []
    try:
        # The updater itself is replaced last, after its dependencies.
        for name in [n for n in targets if n != "update.sh"] + ["update.sh"]:
            target = Path(name)
            mode = 0o755 if name.endswith(".sh") or name == "transfer-install" else 0o644
            replace_file(directory / name, target, mode)
            changed.append(name)
    except (OSError, KeyboardInterrupt) as error:
        # Keep the recovery journal and the original backups even if a
        # second filesystem error prevents restoring one of the files.
        rollback_errors = []
        for name in reversed(changed):
            try:
                if name in existing:
                    source = backup / "release-tools" / name
                    replace_file(source, Path(name), source.stat().st_mode & 0o777)
                else:
                    Path(name).unlink()
            except OSError as exc:
                rollback_errors.append(f"{name}: {exc}")
        if rollback_errors:
            raise OSError("Ошибка замены служебных файлов: " + str(error)
                          + ". Проверьте копии в " + str(backup / "release-tools")
                          + ". Ошибки восстановления: " + ", ".join(rollback_errors)) from error
        raise


def compose(config=None, env=None):
    base = ["docker", "compose", "--ansi", "never", "--project-directory", str(Path.cwd()),
            "--env-file", str(env or ".env"), "-f", str(config or "compose.yaml")]
    if Path("compose.override.yaml").is_file():
        base += ["-f", "compose.override.yaml"]
    return base

def resolved(base):
    return json.loads(capture(*base, "--profile", "*", "config", "--format", "json"))

def component(image):
    match = re.fullmatch(r"mice-([a-z]+):[0-9a-f]{12}", image)
    return match[1] if match and match[1] in COMPONENTS else None

def migrate_detector_env(old, source, doc, env_source):
    """Make legacy global switches editable without changing effective settings.

    Do not copy deployment settings from the update archive. Custom divergent
    per-service settings and explicit override files remain under local control.
    The existing exact resolved-config proof is mandatory before stopping services.
    """
    override = Path("compose.override.yaml")
    override_source = override.read_bytes() if override.is_file() else b""
    changes = {}
    for key in DETECTOR_ENV:
        encoded = key.encode()
        # Support the historical JSON exporter and literal YAML mapping entries.
        # Leave source expressions, comments, anchors and other fields untouched.
        literal = re.compile(rb"(?im)^([ \t]+)(?:\"?" + encoded + rb"\"?|'"
                             + encoded + rb"')([ \t]*:[ \t]*)(?:\"(?:true|false)\"|'(?:true|false)'|true|false)([ \t]*(?:#[^\r\n]*)?)(\r?$)")
        if doc is None:
            present = bool(literal.search(source))
        else:
            present = any(str(spec.get("environment", {}).get(key, "")).lower() in {"true", "false"}
                          for spec in doc["services"].values() if isinstance(spec.get("environment", {}), dict))
        if not present:
            continue
        values = {str(spec["environment"][key]).lower() for spec in old["services"].values()
                  if key in spec.get("environment", {})}
        if len(values) != 1 or not values <= {"true", "false"} or re.search(rb"\b" + encoded + rb"\b", override_source):
            print(f"{key}: нестандартная конфигурация; оставлена без изменений.", flush=True)
            continue
        current = values.pop()
        if key in os.environ and os.environ[key] != current:
            raise ValueError(f"{key}: переменная оболочки перекрывает .env; выполните unset {key} перед обновлением.")
        if doc is None:
            expression = b'"${' + encoded + b':-false}"'
            source = literal.sub(lambda m: m[1] + encoded + m[2] + expression + m[3] + m[4], source)
        else:
            for spec in doc["services"].values():
                environment = spec.get("environment", {})
                if isinstance(environment, dict) and str(environment.get(key, "")).lower() in {"true", "false"}:
                    environment[key] = "${" + key + ":-false}"
        # The previous effective Compose setting wins over any stale dotenv
        # entry. An update must not unexpectedly enable or disable a detector.
        changes[encoded] = current.encode()
        print(f"{key}: текущее значение {current} переносится в .env; "
              "после обновления меняйте его в .env.", flush=True)
    return source, update_revisions(env_source, changes) if changes else env_source, bool(changes)


def cache_topology(cache):
    """Transfer only the fixed infrastructure addition, never source-host paths."""
    spec = copy.deepcopy(cache)
    for key in ('container_name', 'depends_on', 'profiles'):
        spec.pop(key, None)
    spec['networks'] = {'workspace-cache': None}
    spec['volumes'] = [
        {'type': 'volume', 'source': 'resources', 'target': '/mice-metrics'},
        {'type': 'bind', 'source': './scripts/native_resource_probe.sh',
         'target': '/run/mice-resource-probe.sh', 'read_only': True},
    ]
    return {'service': spec, 'network': {'internal': True}}


def add_cache_config(config, topology):
    """The only allowed topology migration: missing cache plus private Web network."""
    if 'workspace-cache' in config['services']:
        return config
    result = copy.deepcopy(config)
    result['services']['workspace-cache'] = copy.deepcopy(topology['service'])
    result.setdefault('networks', {})['workspace-cache'] = copy.deepcopy(topology['network'])
    web = result['services']['web']
    networks = web.setdefault('networks', {'default': None})
    if isinstance(networks, list):
        networks.append('workspace-cache')
    else:
        networks['workspace-cache'] = None
    web.setdefault('environment', {})['MICE_WORKSPACE_REDIS_URL'] = 'redis://workspace-cache:6379/0'
    return result


def add_cache_yaml(source, topology):
    # Keep comments, anchors and all existing deployment fields byte-for-byte.
    # JSON flow mappings are valid YAML; do not dump the installed Compose file.
    text = source.decode()
    newline = '\r\n' if '\r\n' in text else '\n'
    service = json.dumps(topology['service'])
    text, count = re.subn(r'(?m)^services:[ \t]*(?:#[^\r\n]*)?\r?$',
                          lambda m: m[0] + newline + '  workspace-cache: ' + service, text, count=1)
    if count != 1:
        raise ValueError('Неподдерживаемая структура services: безопасное добавление Redis невозможно')
    network = json.dumps(topology['network'])
    if re.search(r'(?m)^networks:', text):
        text = re.sub(r'(?m)^networks:[ \t]*(?:#[^\r\n]*)?\r?$',
                      lambda m: m[0] + newline + '  workspace-cache: ' + network, text, count=1)
    else:
        text += newline + 'networks:' + newline + '  workspace-cache: ' + network + newline
    match = re.search(r'(?ms)^  web:[^\r\n]*\r?\n.*?(?=^  [A-Za-z0-9_-]+:|^\S|\Z)', text)
    if not match:
        raise ValueError('Не найден штатный блок web')
    block = match[0]
    if re.search(r'(?m)^    networks:.*\S', block):
        # Existing YAML anchors or flow mappings must not be rewritten blindly.
        if not re.search(r'(?m)^    networks:[ \t]*\r?$', block):
            raise ValueError('Нестандартные networks Web: безопасное добавление Redis невозможно')
    if re.search(r'(?m)^    networks:[ \t]*\r?$', block):
        network_block = re.search(r'(?ms)^    networks:[ \t]*\r?\n(.*?)(?=^    [A-Za-z_]|\Z)', block)
        mapping = bool(re.search(r'^      [A-Za-z]', network_block[1], re.M))
        entry_network = '      workspace-cache: {}' if mapping else '    - workspace-cache'
        block = re.sub(r'(?m)^    networks:[ \t]*\r?$',
                       lambda m: m[0] + newline + entry_network, block, count=1)
    else:
        block += '    networks: [default, workspace-cache]' + newline
    entry = '      MICE_WORKSPACE_REDIS_URL: redis://workspace-cache:6379/0'
    if re.search(r'(?m)^      MICE_WORKSPACE_REDIS_URL:', block):
        block = re.sub(r'(?m)^      MICE_WORKSPACE_REDIS_URL:[^\r\n]*', entry, block)
    elif re.search(r'(?m)^    environment:[ \t]*\r?$', block):
        block = re.sub(r'(?m)^    environment:[ \t]*\r?$', lambda m: m[0] + newline + entry, block, count=1)
    else:
        raise ValueError('Нестандартный environment Web: безопасное добавление Redis невозможно')
    return (text[:match.start()] + block + text[match.end():]).encode()


def release_candidate(old, rows, directory):
    """Use the verified Git template; keep the target dotenv and override."""
    installed = Path("compose.yaml").read_bytes()
    env_source = Path(".env").read_bytes()
    try:
        doc = json.loads(installed)
    except ValueError:
        doc = None
    # Carry forward the legacy literal detector settings once, if necessary.
    _, env_source, _ = migrate_detector_env(old, installed, doc, env_source)
    updates = {("MICE_" + c.upper() + "_REVISION").encode(): row["tag"].rsplit(":", 1)[1].encode()
               for c, row in rows.items()}
    updates[b"MICE_WEB_REVISION"] = updates[b"MICE_RUNTIME_REVISION"]
    # Infrastructure images are intentionally not part of application updates.
    for service, key in PROTECTED_IMAGE_ENV.items():
        spec = old["services"].get(service)
        if spec:
            image = spec["image"]
            if not re.fullmatch(r"[a-zA-Z0-9_./:@-]+", image):
                raise ValueError("Нет переносимого тега инфраструктуры: " + service)
            updates[key.encode()] = image.encode()
    cfg = directory / "candidate.compose.yaml"
    cfg.write_bytes((directory / "compose.yaml").read_bytes())
    env = directory / "candidate.env"
    env.write_bytes(update_revisions(env_source, updates))
    return cfg, env


def candidate_files(old, rows, directory, release_compose=False):
    if release_compose:
        return release_candidate(old, rows, directory)
    # Legacy packages retain the installed Compose file.
    source = Path("compose.yaml").read_bytes()
    env_source = Path(".env").read_bytes()
    try:
        doc = json.loads(source)
    except ValueError:
        # Source checkout YAML uses revision variables; only the narrow
        # legacy detector-literal migration above is allowed to edit YAML.
        doc = None
    source, env_source, changed = migrate_detector_env(old, source, doc, env_source)
    topology_file = directory / 'workspace-cache.json'
    if topology_file.is_file() and 'workspace-cache' not in old['services']:
        topology = json.loads(topology_file.read_text())
        if doc is None:
            source = add_cache_yaml(source, topology)
        else:
            doc = add_cache_config(doc, topology)
        changed = True
    if doc is not None:
        for name, spec in doc["services"].items():
            c = component(old["services"].get(name, spec)["image"])
            if c and name not in PROTECTED and component(spec.get("image", "")) == c:
                if spec["image"] != rows[c]["tag"]:
                    spec["image"] = rows[c]["tag"]
                    changed = True
        if changed:
            source = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()
    config = directory / "candidate.compose.yaml"
    config.write_bytes(source)

    updates = {("MICE_" + c.upper() + "_REVISION").encode(): row["tag"].rsplit(":", 1)[1].encode()
               for c, row in rows.items()}
    updates[b"MICE_WEB_REVISION"] = updates[b"MICE_RUNTIME_REVISION"]
    # A production Compose with literal image tags needs no dotenv edits.
    # Check overrides too, since they can use the revision variables.
    override = Path("compose.override.yaml")
    config_bytes = source + (override.read_bytes() if override.is_file() else b"")
    updates = {key: value for key, value in updates.items()
               if re.search(rb"\$\{?" + key + rb"\b", config_bytes)}
    # Older exported Compose files still profile the shared visual worker.
    # Enable that existing profile without rewriting the installed topology
    # or changing the optional text-semantic detector flag.
    required = old.get("services", {}).get("semantic", {}).get("profiles", [])
    if required:
        # Older Compose (Astra) supports JSON config but not config --environment.
        # Let Compose itself resolve dotenv and shell precedence in an isolated
        # config-only probe; do not source .env or apply local override files.
        probe = directory / "profile-probe.compose.json"
        probe.write_text(json.dumps({"services": {"profile-probe": {
            "image": old["services"]["semantic"]["image"],
            "environment": {"MICE_PROFILE_PROBE": "${COMPOSE_PROFILES:-}"},
        }}}))
        probe_base = ["docker", "compose", "--ansi", "never", "--project-directory",
                      str(Path.cwd()), "--env-file", ".env", "-f", str(probe)]
        value = resolved(probe_base)["services"]["profile-probe"]["environment"]["MICE_PROFILE_PROBE"]
        profiles = [p.strip() for p in (value or "").split(",") if p.strip()]
        if "*" not in profiles and not set(required).intersection(profiles):
            if "COMPOSE_PROFILES" in os.environ:
                raise ValueError("COMPOSE_PROFILES в оболочке исключает обязательный semantic; выполните unset COMPOSE_PROFILES")
            updates[b"COMPOSE_PROFILES"] = ",".join([*profiles, required[0]]).encode()
    if updates:
        env_source = update_revisions(env_source, updates)
    env = directory / "candidate.env"
    env.write_bytes(env_source)
    return config, env

def update_revisions(source, updates):
    assignment = re.compile(rb"^([ \t]*(?:export[ \t]+)?)([A-Za-z_][A-Za-z0-9_]*)([ \t]*=[ \t]*)(.*)$")
    value = re.compile(rb"""(?:'([^']*)'|"([^"]*)"|([^'"# \t]*))([ \t]*(?:#.*)?)""")
    newline = b"\r\n" if b"\r\n" in source else b"\n"
    lines, seen = [], set()
    multiline = b""
    for line in source.splitlines(keepends=True):
        content = line.rstrip(b"\r\n")
        if multiline:
            if multiline in re.findall(rb"\\.|.", content):
                multiline = b""
            lines.append(line)
            continue
        match = assignment.fullmatch(content)
        if match:
            start = match[4][:1]
            if start in (b"'", b'"') and start not in re.findall(rb"\\.|.", match[4][1:]):
                multiline = start
            if match[2] in updates:
                current = value.fullmatch(match[4])
                if not current:
                    raise ValueError(f"{match[2].decode()}: не удалось прочитать значение в .env")
                quote = start if current[1] is not None or current[2] is not None else b""
                key = match[2]
                line = match[1] + key + match[3] + quote + updates[key] + quote + current[4] + line[len(content):]
                seen.add(key)
        lines.append(line)
    extra = [key + b"=" + val + newline for key, val in updates.items() if key not in seen]
    if extra and lines and not lines[-1].endswith(b"\n"):
        lines.append(newline)
    return b"".join(lines + extra)


def verify_config(old, new, rows, topology=None):
    expected = copy.deepcopy(old)
    if topology is not None:
        expected = add_cache_config(expected, topology)
        # Compose resolves implicit network names and bind paths on the target.
        added = new['services']['workspace-cache']
        normalized = copy.deepcopy(topology['service'])
        normalized['networks'] = added.get('networks')
        if set(added.get('networks', {})) != {'workspace-cache'}:
            raise ValueError('Недопустимая сеть Redis')
        mounts = added.get('volumes', [])
        if len(mounts) != 2 or mounts[0].get('target') != '/mice-metrics' or mounts[0].get('source') != 'resources':
            raise ValueError('Недопустимый том Redis')
        probe = next((v for v in mounts if v.get('target') == '/run/mice-resource-probe.sh'), {})
        if (probe.get('source') != str(Path('scripts/native_resource_probe.sh').resolve())
                or not probe.get('read_only') or probe.get('type') != 'bind'):
            raise ValueError('Недопустимый probe Redis')
        normalized['volumes'] = mounts
        if normalized != added:
            raise ValueError('Конфигурация Redis отличается от проверенного пакета')
        expected['services']['workspace-cache'] = added
        network = new.get('networks', {}).get('workspace-cache', {})
        if not network.get('internal') or network.get('ipam') or set(network) - {'internal', 'name', 'ipam'}:
            raise ValueError('Redis требует внутреннюю сеть')
        expected['networks']['workspace-cache'] = network
    for name, spec in expected["services"].items():
        c = component(spec["image"])
        if c and name not in PROTECTED:
            spec["image"] = rows[c]["tag"]
    if new != expected:
        raise ValueError("Новая конфигурация меняет не только прикладные образы. Обновление запрещено.")

def verify_release_config(old, new, rows, cache):
    """Validate the new topology without allowing data/infra replacement."""
    if old.get("name") != new.get("name"):
        raise ValueError("Новый Compose меняет имя проекта")
    for name, spec in old.get("volumes", {}).items():
        target = new.get("volumes", {}).get(name)
        if not target or target.get("name") != spec.get("name"):
            raise ValueError("Новый Compose меняет существующий том: " + name)
    services = new["services"]
    for name in PROTECTED - {"workspace-cache"}:
        previous = old["services"].get(name)
        current = services.get(name)
        if previous is None and current is None:
            continue
        if not previous or not current or previous["image"] != current["image"]:
            raise ValueError("Новый Compose меняет защищённый образ: " + name)
        def mounts(spec):
            return {v["target"]: (v.get("type"), v.get("source")) for v in spec.get("volumes", [])}
        for target, mount in mounts(previous).items():
            if mounts(current).get(target) != mount:
                raise ValueError("Новый Compose меняет подключение защищённого тома: " + name)
        for network in previous.get("networks", {}):
            if (network not in current.get("networks", {}) or
                    old.get("networks", {}).get(network, {}).get("name") !=
                    new.get("networks", {}).get(network, {}).get("name")):
                raise ValueError("Новый Compose меняет сеть защищённого сервиса: " + name)
    if not cache or services.get("workspace-cache", {}).get("image") != cache["image"]:
        raise ValueError("Новый Compose не соответствует образу Redis из пакета")
    if set(services["workspace-cache"].get("networks", {})) != {"workspace-cache"} or not new.get("networks", {}).get("workspace-cache", {}).get("internal"):
        raise ValueError("Redis требует отдельную внутреннюю сеть")
    previous_cache = old["services"].get("workspace-cache")
    if previous_cache and previous_cache["image"] != cache["image"]:
        raise ValueError("Новый Compose меняет работающий образ Redis")
    for name, spec in services.items():
        if name in PROTECTED:
            continue
        c = component(spec.get("image", ""))
        if not c or spec["image"] != rows[c]["tag"]:
            raise ValueError("Нет проверенного образа для сервиса: " + name)
    if not {"web", "frontend", "migrate", "semantic", "parser"} <= services.keys():
        raise ValueError("В новом Compose отсутствуют обязательные сервисы")


def release_services(candidate, config, running):
    # Compose evaluates local COMPOSE_PROFILES, not profiles on the build host.
    enabled = set(capture(*candidate, "config", "--services").splitlines())
    return ((enabled | running | {"semantic", "ocr-deep"}) & config["services"].keys()) - PROTECTED - {"migrate"}


def service_states(base, service):
    ids = capture(*base, "ps", "-a", "-q", service).splitlines()
    if not ids:
        return []
    return [c["State"] for c in json.loads(capture("docker", "inspect", *ids))
            if (c["Config"].get("Labels") or {}).get("com.docker.compose.oneoff", "").lower() != "true"]

def health(base, service):
    print("Запуск: " + service, flush=True)
    for attempt in range(3):
        try:
            compose_up_local(base, service, "-d")
            break
        except subprocess.CalledProcessError:
            states = service_states(base, service)
            # Retry a daemon failure only before application execution.
            if attempt == 2 or not states or any(s["Status"] != "created" for s in states):
                raise
            time.sleep(5)
    deadline = time.monotonic() + 300
    while True:
        states = service_states(base, service)
        if states and all(s["Status"] == "running" and not s.get("Restarting")
                          and s.get("Health", {}).get("Status", "healthy") == "healthy"
                          for s in states):
            return
        if any(s["Status"] in ("dead", "exited", "restarting")
               or s.get("OOMKilled")
               or s.get("Health", {}).get("Status") == "unhealthy" for s in states):
            raise ValueError("Ошибка запуска " + service + ": " + json.dumps(states))
        if time.monotonic() >= deadline:
            raise ValueError("Таймаут готовности " + service + ": " + json.dumps(states))
        time.sleep(2)

def database_identity(base, config):
    ids = capture(*base, "ps", "-q", "db").splitlines()
    if len(ids) != 1:
        raise ValueError("Ожидался один работающий контейнер PostgreSQL")
    db = json.loads(capture("docker", "inspect", ids[0]))[0]
    expected = config["volumes"]["postgres"]["name"]
    mounts = [m for m in db["Mounts"] if m["Destination"] == "/var/lib/postgresql/data"]
    if len(mounts) != 1 or mounts[0]["Type"] != "volume" or mounts[0]["Name"] != expected:
        raise ValueError("Том PostgreSQL не соответствует целевой конфигурации")
    return (db["Id"], expected)

def compose_run_local(base, service, *args, mounts=()):
    # Older Compose (including Astra) does not support run --pull.
    # Require the verified local image, and set pull_policy in a temporary
    # override so even a target configured with pull_policy: always stays offline.
    config = resolved(base)
    image = config["services"][service]["image"]
    inspect(image)
    with tempfile.TemporaryDirectory(prefix="mice-compose-run-") as tmp:
        override = Path(tmp) / "offline.json"
        override.write_text(json.dumps({"services": {service: {"pull_policy": "never"}}}))
        options = [part for mount in mounts for part in ("--volume", mount)]
        if mounts:
            options += ["--user", "0"]
        run(*base, "-f", override, "run", "--rm", "-T", "--no-deps", *options,
            "--entrypoint", "python", service, *args)

def apply_threat_seed(base, directory, action):
    if (directory / THREAT_SEED).is_file():
        compose_run_local(base, "web", "/release/scripts/deployment_database.py", action,
                          "/release/" + THREAT_SEED, mounts=(f"{directory}:/release:ro",))

def compose_up_local(base, service, *args):
    # Serial, local-only startup also works on Astra Compose without --pull.
    image = resolved(base)["services"][service]["image"]
    inspect(image)
    with tempfile.TemporaryDirectory(prefix="mice-compose-up-") as tmp:
        override = Path(tmp) / "offline.json"
        override.write_text(json.dumps({"services": {service: {"pull_policy": "never"}}}))
        run(*base, "-f", override, "up", "--no-deps", "--no-build", *args, service)


def check_migration_direction(base):
    # Reject known schema downgrades before stopping the live application.
    code = (
        "from django.db import connection; "
        "from django.db.migrations.executor import MigrationExecutor; "
        "e=MigrationExecutor(connection); "
        "known=set(e.loader.disk_migrations); "
        "known.update(x for m in e.loader.disk_migrations.values() for x in m.replaces); "
        "unknown=set(e.loader.applied_migrations)-known; "
        "import sys; "
        "sys.exit('Unknown applied migrations: '+repr(sorted(unknown))) if unknown else None; "
        "sys.exit('Backward migrations are not supported') if "
        "any(back for _,back in e.migration_plan(e.loader.graph.leaf_nodes())) else None"
    )
    compose_run_local(base, "web", "manage.py", "shell", "-c", code)
    compose_run_local(base, "web", "manage.py", "migrate", "--plan")
    compose_run_local(base, "web", "manage.py", "check_update_ready")

def apply(package, yes, bootstrap=None, skip_script_check=False):
    if not Path(".env").is_file() or not Path("compose.yaml").is_file():
        raise ValueError("Запустите update.sh из каталога существующей установки MICE")
    state = Path(".mice-update")
    if state.is_symlink():
        raise ValueError("Каталог резервных копий .mice-update не должен быть ссылкой")
    state.mkdir(exist_ok=True, mode=0o700)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = state / "in-progress"
        if pending.exists():
            raise ValueError("Предыдущее обновление не завершено: " + pending.read_text())
        with tempfile.TemporaryDirectory(prefix="payload-", dir=str(state)) as tmp:
            directory = Path(tmp).resolve()
            print(f"[1/7] Проверка архива {package.name}", flush=True)
            rows, identities = unpack(package, directory)
            if bootstrap is not None:
                bundled = directory / "update.sh"
                if not bundled.is_file():
                    raise ValueError("В пакете отсутствует update.sh.")
                if digest(bootstrap) != digest(bundled):
                    if not skip_script_check:
                        raise ValueError("update.sh не соответствует пакету update.tar.gz. Распакуйте внешний архив заново.")
                    print("ВНИМАНИЕ: отключена сверка запускаемого update.sh с копией в пакете. Остальные проверки действуют.", file=sys.stderr, flush=True)
            targets = tool_targets(directory)
            print(f"[2/7] Проверка установки {Path.cwd()}", flush=True)
            base = compose()
            old = resolved(base)
            cache = json.loads((directory / "manifest.json").read_text()).get("workspace_cache")
            cache_ids = (verify_saved(directory / 'workspace-cache.tar',
                {'cache': {'tag': cache['image'], 'id': cache['id']}})[cache['image']] if cache else set())
            topology_file = directory / 'workspace-cache.json'
            topology = json.loads(topology_file.read_text()) if topology_file.is_file() and 'workspace-cache' not in old['services'] else None
            if cache and cache['image'] != 'redis:7.4.12-alpine3.22':
                raise ValueError('Неподдерживаемая версия Redis')
            release_compose = (directory / "compose.yaml").is_file()
            if not release_compose and 'workspace-cache' not in old['services'] and cache and topology is None:
                raise ValueError('В пакете отсутствует конфигурация Redis')
            cfg, env = candidate_files(old, rows, directory, release_compose)
            candidate = compose(cfg, env)
            new = resolved(candidate)
            if release_compose:
                verify_release_config(old, new, rows, cache)
            else:
                verify_config(old, new, rows, topology)
            # Do not silently overwrite an existing image tag.
            local = set(capture("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines())
            if cache and cache['image'] in local and inspect(cache['image'])['Id'] not in cache_ids:
                raise ValueError('Локальный тег Redis занят другим образом; перезапись запрещена')
            for row in rows.values():
                if row["tag"] in local:
                    verify_image(row, identities[row["tag"]])
            run(*base, "exec", "-T", "db", "sh", "-c",
                'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"')
            running = set(capture(*base, "ps", "--status", "running", "--services").splitlines())
            if not {"db", "rabbitmq", "web", "frontend"} <= running:
                raise ValueError("Требуется работающая установка MICE")
            if "migrate" in running:
                raise ValueError("Миграция уже выполняется; обновление запрещено")
            if any(component(old["services"][n]["image"]) != "runtime" for n in ("web", "migrate")):
                raise ValueError("Неподдерживаемые образы web/migrate")
            db_identity = database_identity(base, old)
            app = sorted(running - PROTECTED - {"migrate"})
            if any(name not in old["services"] or not component(old["services"][name]["image"]) for name in app):
                raise ValueError("Обнаружены неподдерживаемые работающие сервисы")
            start_app = release_services(candidate, new, set(app)) if release_compose else set(app)
            if release_compose:
                print("Новый compose.yaml из пакета. Локальные .env и compose.override.yaml сохраняются; "
                      "прямые правки старого Compose остаются только в резервной копии.", flush=True)
                print("Будут запущены: " + ", ".join(sorted(start_app)), flush=True)
            print("Обновление существующей БД, без импорта данных из WSL.")
            print("Будут временно остановлены: " + ", ".join(app))
            if not yes and input("Продолжить? [y/N]: ").strip().lower() not in ("y", "yes", "да"):
                return
            print("[3/7] Загрузка образов и проверка плана миграций", flush=True)
            run("docker", "load", "-i", directory / "images.tar")
            if cache and cache['image'] not in local:
                run('docker', 'load', '-i', directory / 'workspace-cache.tar')
                if inspect(cache['image'])['Id'] not in cache_ids:
                    raise ValueError('ID загруженного Redis не соответствует манифесту')
            for row in rows.values():
                verify_image(row, identities[row["tag"]])
            check_migration_direction(candidate)
            apply_threat_seed(candidate, directory, "check-threat-release")
            print("[4/7] Резервное копирование настроек, скриптов и БД", flush=True)
            backup = Path(tempfile.mkdtemp(prefix="backup-", dir=str(state))).resolve()
            for name in (".env", "compose.yaml", "compose.override.yaml"):
                if Path(name).is_file():
                    shutil.copy2(name, str(backup / name))
            shutil.copy2(str(cfg), str(backup / "candidate.compose.yaml"))
            shutil.copy2(str(env), str(backup / "candidate.env"))
            (backup / "running.json").write_text(json.dumps(app))
            (backup / "database-identity.json").write_text(json.dumps(db_identity))
            existing_tools = backup_tools(targets, backup)
            pending.write_text(str(backup) + "\n")
            print("Резервная копия: " + str(backup), flush=True)
            # First stop ingress, then workers and the rest of the application.
            for name in [n for n in ("frontend", "smtp", "directory-import", "web") if n in app] + [n for n in app if n not in ("frontend", "smtp", "directory-import", "web")]:
                run(*base, "stop", "-t", "60", name)
            try:
                # No DDL has run: a job arriving after the first check can
                # safely abort back to the original containers/configuration.
                compose_run_local(candidate, "web", "manage.py", "check_update_ready")
            except (subprocess.CalledProcessError, ValueError):
                run(*base, "start", *app)
                pending.unlink()
                raise
            with (backup / "database.dump").open("wb") as dump:
                run(*base, "exec", "-T", "db", "sh", "-c",
                    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc', stdout=dump)
            if not (backup / "database.dump").stat().st_size:
                raise ValueError("Пустая резервная копия")
            with (backup / "database.dump").open("rb") as dump:
                run(*base, "exec", "-T", "db", "pg_restore", "-f", "/dev/null", stdin=dump)
            (backup / "database.sha256").write_text(digest(backup / "database.dump") + "\n")
            print("[5/7] Миграции БД и применение ревизий", flush=True)
            compose_up_local(candidate, "migrate", "--force-recreate", "--exit-code-from", "migrate")
            compose_run_local(candidate, "web", "manage.py", "migrate", "--check")
            apply_threat_seed(candidate, directory, "install-threat-release")
            # Install the verified template and the target dotenv with new image tags.
            for src, dst in ((cfg, Path("compose.yaml")), (env, Path(".env"))):
                if src.read_bytes() == dst.read_bytes():
                    continue
                replace_file(src, dst, dst.stat().st_mode & 0o777)
            if release_compose:
                if resolved(base) != new:
                    raise ValueError("Установленный Compose отличается от проверенного")
            else:
                verify_config(old, resolved(base), rows, topology)
            if database_identity(base, old) != db_identity:
                raise ValueError("Контейнер или том PostgreSQL изменился")
            print("[6/7] Запуск сервисов и проверка API", flush=True)
            # Install the verified probe before first start; no running Redis is
            # stopped or recreated by an ordinary application update.
            if topology is not None or release_compose:
                probe = directory / 'scripts/native_resource_probe.sh'
                if not probe.is_file():
                    raise ValueError('В пакете отсутствует resource probe Redis')
                replace_file(probe, Path('scripts/native_resource_probe.sh'), 0o755)
            if cache and 'workspace-cache' not in running:
                health(base, 'workspace-cache')
            # Start each service in dependency order, serially on Astra.
            waiting = set(start_app)
            if "semantic" in new["services"]:
                waiting.add("semantic")
            while waiting:
                ready = [n for n in sorted(waiting) if not
                         (set(new["services"][n].get("depends_on", {})) & waiting)]
                if not ready:
                    raise ValueError("Циклические зависимости")
                for name in ready:
                    health(base, name)
                    waiting.remove(name)
            run(*base, "exec", "-T", "web", "python", "-c",
                "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=10).read()")
            if release_compose:
                run(*base, "exec", "-T", "semantic", "python", "-c",
                    "import urllib.request; urllib.request.urlopen('http://parser:8090/health', timeout=10).read()")
            if database_identity(base, old) != db_identity:
                raise ValueError("Контейнер или том PostgreSQL изменился")
            print("[7/7] Завершение обновления", flush=True)
            publish_tools(directory, targets, backup, existing_tools)
            pending.unlink()
            print("Обновление завершено. БД и настройки сохранены. Резервная копия: " + str(backup))

def installation_directory(path):
    return (path / ".env").is_file() and (path / "compose.yaml").is_file()


def resolve_update(args, script_path, current):
    """No-argument launch from an extracted package or its installation."""
    current = current.resolve()
    script = Path(script_path).resolve() if script_path else None
    if args.archive:
        archive = Path(args.archive).resolve()
        target = Path(args.directory).resolve() if args.directory else current
        return archive, target, None
    if script is None or not script.is_file():
        raise ValueError("Запустите update.sh из распакованного архива")
    archive = script.parent / PAYLOAD_NAME
    if not archive.is_file():
        raise ValueError(f"Рядом с {script.name} отсутствует {PAYLOAD_NAME}. Распакуйте внешний архив в отдельный каталог.")
    if args.directory:
        target = Path(args.directory).resolve()
    else:
        # Anchor the choice to the package location. In particular, invoking
        # a package by absolute path from another installation must not update it.
        target = next((path for path in script.parents if installation_directory(path)), None)
        if target is None and installation_directory(current):
            target = current
        if target is None:
            raise ValueError("Не найден каталог установки MICE. Распакуйте пакет в его отдельный подкаталог или запустите update.sh из каталога установки.")
    if not installation_directory(target):
        raise ValueError("Каталог существующей установки MICE не найден: " + str(target))
    return archive, target, script


def main():
    parser = argparse.ArgumentParser(description="Офлайн-обновление прикладных образов MICE")
    parser.add_argument("archive", nargs="?")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--skip-script-check", action="store_true",
                        help="Разовая диагностика: не требовать совпадения запускаемого update.sh с проверенной копией в архиве")
    parser.add_argument("--directory", help="Каталог существующей установки MICE (по умолчанию текущий)")
    args = parser.parse_args()
    if args.prepare:
        if args.skip_script_check:
            parser.error("--skip-script-check используется только при обновлении")
        if args.directory:
            parser.error("--directory используется только для применения обновления")
        prepare(args.output)
    else:
        archive, target, bootstrap = resolve_update(
            args, os.environ.get("MICE_UPDATE_SCRIPT_PATH"), Path.cwd())
        os.chdir(target)
        apply(archive, args.yes, bootstrap=bootstrap, skip_script_check=args.skip_script_check)
if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, EOFError, subprocess.CalledProcessError, tarfile.TarError, KeyboardInterrupt) as error:
        print("Ошибка обновления: " + (str(error) or "операция прервана"), file=sys.stderr)
        if "--prepare" not in sys.argv[1:]:
            print("Если обновление началось, проверьте .mice-update/in-progress и резервную копию. Автоматический откат БД не выполняется.", file=sys.stderr)
        sys.exit(130 if isinstance(error, KeyboardInterrupt) else 1)
PY
