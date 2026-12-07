"""Signed incremental offline updates; uses the existing MICE installer primitives."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile

try:
    from . import deployment_bundle as bundle
except ImportError:
    import deployment_bundle as bundle

REVISION = re.compile(r"^MICE_[A-Z0-9_]+_REVISION$")
MANAGED = ("compose.yaml", "install.sh", "update.sh", "export-update.sh", "export.sh",
           "install-deployment.sh", "transfer-install", "scripts/deployment_bundle.py",
           "scripts/deployment_database.py", "scripts/deployment_update.py")
STATE = ".mice-update"


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def fingerprint(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def dotenv(path):
    values = {}
    for line in path.read_text().splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if match:
            values[match[1]] = match[2].strip("\"\x27")
    return values


def image_identity(row):
    labels = row["Config"].get("Labels") or {}
    return {"layers": row["RootFS"].get("Layers", []),
            "source": labels.get("mice.source.sha256", ""),
            "revision": labels.get("org.opencontainers.image.revision", ""),
            "platform": [row.get("Os"), row.get("Architecture"), row.get("Variant", "")],
            "config": fingerprint({key: row["Config"].get(key) for key in
                       ("User", "Env", "Entrypoint", "Cmd", "WorkingDir", "Healthcheck", "Labels", "Volumes")})}


def same_image(left, right):
    # Docker 24 returns a config ID; Docker 29 may return a manifest ID.
    return all(left.get(key) == right.get(key) for key in ("layers", "source", "platform", "config"))


def resolved(directory, project, all_profiles=True, env=None, compose_path=None):
    command = bundle.compose(directory, project, env)
    if compose_path:
        command[-1] = compose_path
    if all_profiles:
        command += ["--profile", "*"]
    return json.loads(bundle.capture(command + ["config", "--format", "json"]))


def inventory(directory, project):
    directory = Path(directory).resolve()
    config = resolved(directory, project)
    active = resolved(directory, project, False)
    containers = bundle.running_containers(project)
    images, services = {}, {}
    for name, spec in sorted(config["services"].items()):
        tag = spec["image"]
        services[name] = tag
        if tag not in images:
            images[tag] = image_identity(bundle.inspect("image", tag))
    # A running service may intentionally retain an older component revision.
    for container in containers:
        name = container["Config"]["Labels"]["com.docker.compose.service"]
        tag = container["Config"]["Image"]
        identity = image_identity(bundle.inspect("image", container["Image"]))
        if tag in images and not same_image(images[tag], identity):
            raise ValueError("Локальный тег не соответствует контейнеру: " + name)
        images[tag] = identity
        services[name] = tag
    files = {relative: bundle.digest(directory / relative) for relative in MANAGED
             if (directory / relative).is_file() and not (directory / relative).is_symlink()}
    base = directory / STATE / "compose-base.yaml"
    env = dotenv(directory / ".env")
    local_compose = (directory / 'compose.yaml').read_text()
    for key, value in env.items():
        if value and re.search(r'PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY', key) and value in local_compose:
            raise ValueError('Compose содержит открытый секрет: перенесите в .env: ' + key)
    result = {"version": 2, "project": project, "services": services, "images": images,
              "files": files, "enabled": sorted(active["services"]),
              "running": sorted({c["Config"]["Labels"]["com.docker.compose.service"] for c in containers}),
              "env_keys": sorted(env), "env_fingerprint": bundle.digest(directory / ".env"),
              "compose_base": base.read_text() if base.is_file() else None,
              "compose_local": (directory / "compose.yaml").read_text()}
    result["release"] = fingerprint({"services": services, "files": files})
    return result


def plan(baseline, target):
    if baseline.get("version") != 2 or target.get("version") != 2:
        raise ValueError("Неподдерживаемая версия манифеста")
    images = sorted(tag for tag, row in target["images"].items()
                    if not any(same_image(old, row) for old in baseline["images"].values()))
    bundle.check_layer_depth([(tag, len(target["images"][tag]["layers"])) for tag in images],
                             bundle.PORTABLE_LAYER_LIMIT, "Пакет обновления")
    files = sorted(path for path in target["files"] if baseline["files"].get(path) != target["files"][path])
    if not set(files).issubset(MANAGED):
        raise ValueError("Неизвестный управляемый файл")
    affected = sorted(name for name, tag in target["services"].items()
                      if name not in baseline["services"] or not same_image(
                          baseline["images"][baseline["services"][name]], target["images"][tag]))
    return {"images": images, "files": files, "services": affected,
            "removed_services": sorted(set(baseline["services"]) - set(target["services"]))}


def safe_path(name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts or "\\" in name or str(path) != name:
        raise ValueError("Небезопасный путь архива: " + name)
    return path


def unpack(archive, destination):
    with tarfile.open(str(archive), "r:gz") as stream:
        members = stream.getmembers()
        names = set()
        total = 0
        for member in members:
            safe_path(member.name)
            if member.name in names or not member.isfile() or member.size < 0:
                raise ValueError("Недопустимый элемент архива: " + member.name)
            names.add(member.name)
            total += member.size
        bundle.check_space(destination, total + 64 * 1024 ** 2)
        for member in members:
            path = destination / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with stream.extractfile(member) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
            path.chmod(0o600)


def sign(manifest, key, signature):
    bundle.run(["openssl", "dgst", "-sha256", "-sign", key, "-out", signature, manifest])


def verify_signature(manifest, key, signature):
    if not key.is_file() or key.is_symlink():
        raise ValueError("Не найден заранее доверенный публичный ключ: " + str(key))
    result = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(key),
                             "-signature", str(signature), str(manifest)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError("Подпись пакета недействительна или ключ не доверен")


def verify_package(stage, key):
    manifest_path = stage / "update-manifest.json"
    verify_signature(manifest_path, key, stage / "update-manifest.sig")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("version") != 2:
        raise ValueError("Неподдерживаемый пакет обновления")
    expected = set(manifest["checksums"]) | {"update-manifest.json", "update-manifest.sig"}
    actual = {p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()}
    if actual != expected:
        raise ValueError("Состав архива не соответствует подписанному манифесту")
    for name, checksum in manifest["checksums"].items():
        safe_path(name)
        if bundle.digest(stage / name) != checksum:
            raise ValueError("Повреждён файл пакета: " + name)
    for name in manifest["delta"]["files"]:
        if name not in MANAGED:
            raise ValueError("Запрещена замена файла: " + name)
    allowed = {'files/' + name for name in manifest['delta']['files']}
    if manifest['delta']['images']:
        allowed.add('images.tar')
    if set(manifest['checksums']) != allowed:
        raise ValueError('Подписанный состав не соответствует плану обновления')
    if manifest["delta"]["removed_services"]:
        raise ValueError("Автоматическое удаление сервисов запрещено")
    if (stage / "images.tar").exists():
        bundle.check_layer_depth(bundle.archive_layer_depths(stage / "images.tar"),
                                 bundle.PORTABLE_LAYER_LIMIT, "Обновление")
        verify_image_archive(stage / "images.tar", manifest)
    elif manifest["delta"]["images"]:
        raise ValueError("Отсутствуют образы обновления")
    return manifest


def verify_image_archive(path, manifest):
    with tarfile.open(str(path), "r:") as archive:
        entries = json.load(archive.extractfile("manifest.json"))
        tags = {}
        for entry in entries:
            safe_path(entry["Config"])
            for layer in entry["Layers"]:
                safe_path(layer)
            config = json.load(archive.extractfile(entry["Config"]))
            for tag in entry.get("RepoTags") or []:
                tag = tag.removeprefix("docker.io/library/") if hasattr(tag, "removeprefix") else tag.replace("docker.io/library/", "", 1)
                tags[tag] = config
        if set(tags) != set(manifest["delta"]["images"]):
            raise ValueError("Архив содержит неожиданные теги образов")
        for tag, config in tags.items():
            expected = manifest["target"]["images"][tag]
            row = {"Config": config["config"], "RootFS": {"Layers": config["rootfs"]["diff_ids"]},
                   "Os": config["os"], "Architecture": config["architecture"], "Variant": config.get("variant", "")}
            if not same_image(image_identity(row), expected):
                raise ValueError("Идентичность образа не подтверждена: " + tag)


def merge_compose(base, local, incoming):
    if local == base or local == incoming:
        return incoming
    if incoming == base:
        return local
    with tempfile.TemporaryDirectory(prefix="mice-merge-") as name:
        directory = Path(name)
        for filename, text in (("local", local), ("base", base), ("incoming", incoming)):
            (directory / filename).write_text(text)
        result = subprocess.run(["git", "merge-file", "-p", str(directory / "local"),
                                 str(directory / "base"), str(directory / "incoming")],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode:
            raise ValueError("Конфликт трёхстороннего сравнения compose.yaml; установка не изменена")
        return result.stdout


def validate_compose(before, after):
    """Fail closed on removed services, storage changes and reduced isolation."""
    for name, old in before["services"].items():
        if name not in after["services"]:
            raise ValueError("Удаление сервиса запрещено: " + name)
        new = after["services"][name]
        for key in ("volumes", "ports", "networks", "user", "read_only", "cap_drop", "security_opt",
                    "privileged", "pid", "ipc", "network_mode", "devices", "cap_add"):
            if old.get(key) != new.get(key):
                raise ValueError("Требуется ручная проверка %s: %s" % (name, key))
        for key in ("mem_limit", "cpus", "pids_limit"):
            if key in old and (key not in new or float(new[key]) <= 0 or float(new[key]) > float(old[key])):
                raise ValueError("Ослабление ресурсного ограничения %s: %s" % (name, key))
    for name, new in after["services"].items():
        if name not in before["services"]:
            if (new.get("privileged") or not new.get("read_only") or "ALL" not in new.get("cap_drop", [])
                    or not any("no-new-privileges" in item for item in new.get("security_opt", []))
                    or not new.get("mem_limit") or not new.get("cpus") or new.get("devices")
                    or new.get("network_mode") == "host"):
                raise ValueError("Новый сервис не удовлетворяет политике безопасности: " + name)
            if any("docker.sock" in str(v) for v in new.get("volumes", [])):
                raise ValueError("Docker Socket запрещён: " + name)
    for key in ("volumes", "networks", "secrets", "configs"):
        for name, value in before.get(key, {}).items():
            if after.get(key, {}).get(name) != value:
                raise ValueError("Изменение существующего ресурса запрещено: %s/%s" % (key, name))


def export_update(directory, project, baseline_path, output, signing_key):
    baseline = json.loads(baseline_path.read_text())
    target = inventory(directory, project)
    # Export candidate tags from Compose, never substitute older running workers.
    export_config = resolved(directory, project)
    target['services'] = {name: spec['image'] for name, spec in export_config['services'].items()}
    target['images'] = {tag: image_identity(bundle.inspect('image', tag))
                        for tag in set(target['services'].values())}
    target['release'] = fingerprint({'services': target['services'], 'files': target['files']})
    delta = plan(baseline, target)
    if delta["removed_services"]:
        raise ValueError("Экспорт с удалением сервисов запрещён")
    if "compose.yaml" in delta["files"] and not baseline.get("compose_base"):
        raise ValueError("Нет эталона Compose: требуется проверенная регистрация исходной установки")
    env = dotenv(directory / ".env")
    components = {tag.split(':')[0].replace('mice-', '').upper() for tag in delta['images']}
    env_delta = {key: value for key, value in env.items() if REVISION.fullmatch(key)
                 and key[len('MICE_'):-len('_REVISION')] in components}
    # Export defaults only for explicitly public variables; never transfer credentials.
    for key, value in env.items():
        if key not in baseline.get("env_keys", []) and key.startswith("MICE_") and not REVISION.fullmatch(key):
            if any(word in key for word in ("PASSWORD", "SECRET", "TOKEN", "KEY", "URL", "HOST", "PORT")):
                raise ValueError("Новая переменная требует локального значения: " + key)
            env_delta[key] = value
    for tag in delta['images']:
        component = tag.split(':')[0].replace('mice-', '').upper()
        variable = 'MICE_' + component + '_REVISION'
        if variable not in env_delta:
            raise ValueError('Не задана переменная ревизии для образа: ' + variable)
    with tempfile.TemporaryDirectory(prefix=".mice-export-update-", dir=output.parent) as name:
        stage = Path(name)
        for relative in delta["files"]:
            destination = stage / "files" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(directory / relative, destination)
        if delta["images"]:
            bundle.run(["docker", "save", "-o", stage / "images.tar", *delta["images"]])
        manifest = {"version": 2, "baseline": baseline, "target": target, "delta": delta,
                    "env": env_delta, "created": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        manifest["checksums"] = {p.relative_to(stage).as_posix(): bundle.digest(p)
                                 for p in stage.rglob("*") if p.is_file()}
        bundle.private_json(stage / "update-manifest.json", manifest)
        sign(stage / "update-manifest.json", signing_key, stage / "update-manifest.sig")
        if delta['images']:
            verify_image_archive(stage / 'images.tar', manifest)
        with tarfile.open(str(output), "w:gz") as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.add(str(path), arcname=path.relative_to(stage).as_posix(), recursive=False)
    print("Пакет создан: %s; образов: %s; файлов: %s" % (output, len(delta["images"]), len(delta["files"])))


@contextlib.contextmanager
def update_lock(directory):
    root = directory / STATE
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Другое обновление уже выполняется")
        yield root


def write_state(root, state):
    bundle.save_install_state(root / "journal.json", state)


def publish_status(directory, project, state):
    """Only a redacted JSON value enters DB; web never gets Docker access."""
    public = {key: state.get(key) for key in ("release", "result", "phase", "history", "components", "inventory")}
    helper = ("import json; from records.models import Setting; "
              "Setting.objects.update_or_create(key='ui:system-update', "
              "defaults={'value':json.loads(" + repr(json.dumps(public)) + ")})")
    bundle.run(bundle.compose(directory, project) + ["exec", "-T", "web", "python", "manage.py", "shell", "-c", helper])


def check_baseline(current, baseline):
    for key in ("services", "files", "env_fingerprint", "enabled", "running"):
        if current.get(key) != baseline.get(key):
            raise ValueError("Исходное состояние изменилось: " + key)
    for tag, expected in baseline["images"].items():
        if tag not in current["images"] or not same_image(expected, current["images"][tag]):
            raise ValueError("Изменился исходный образ: " + tag)


def preflight(directory, project, stage, manifest):
    current = inventory(directory, project)
    check_baseline(current, manifest["baseline"])
    for relative in manifest['delta']['files']:
        path = directory / relative
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
            raise ValueError('Символическая ссылка в пути установки: ' + relative)
    for tag in manifest['delta']['images']:
        if tag in current['images'] and not same_image(current['images'][tag], manifest['target']['images'][tag]):
            raise ValueError('Запрещено заменять существующий тег образа: ' + tag)
    platform = bundle.capture(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]).strip()
    for tag in manifest["delta"]["images"]:
        if "/".join(manifest["target"]["images"][tag]["platform"][:2]) != platform:
            raise ValueError("Несовместимая архитектура образа: " + tag)
    files = manifest["delta"]["files"]
    local = (directory / "compose.yaml").read_text()
    incoming = (stage / "files/compose.yaml").read_text() if "compose.yaml" in files else local
    merged = merge_compose(manifest["baseline"].get("compose_base") or local, local, incoming)
    candidate = stage / "candidate.yaml"
    candidate.write_text(merged)
    env_path = stage / "candidate.env"
    shutil.copy2(directory / ".env", env_path)
    current_env = dotenv(env_path)
    changes = {key: value for key, value in manifest["env"].items()
               if REVISION.fullmatch(key) or key not in current_env}
    bundle.update_env(env_path, changes)
    config = resolved(directory, project, env=env_path, compose_path=candidate)
    before = resolved(directory, project)
    validate_compose(before, config)
    active = resolved(directory, project, False, env_path, candidate)
    for name, spec in config["services"].items():
        if spec["image"] not in manifest["target"]["images"]:
            raise ValueError("Образ отсутствует в целевом манифесте: " + name)
    raw_services = merged.splitlines()
    for tag in manifest['delta']['images']:
        if any('image:' in line and tag in line for line in raw_services):
            raise ValueError('Ревизия образа должна задаваться через .env, а не YAML: ' + tag)
    affected = set(manifest["delta"]["services"])
    affected.update(name for name, spec in config["services"].items() if before["services"].get(name) != spec)
    affected = sorted(name for name in affected if name in active["services"]
                      and (name in current["running"] or name not in before["services"]))
    bundle.installation_plan(active, ["*"])
    bundle.check_space(directory, sum(p.stat().st_size for p in stage.rglob("*") if p.is_file()) * 3 + 512 * 1024 ** 2)
    return {"services": affected, "compose": merged, "env": env_path.read_text(),
            "config": config, "active": active, "incoming": incoming}


def backup_files(directory, root, manifest):
    backup = root / "backup"
    backup.mkdir(mode=0o700, exist_ok=True)
    for relative in set(manifest["delta"]["files"]) | {".env", "compose.yaml"}:
        source = directory / relative
        if source.exists():
            target = backup / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(source, target)


def replace_file(path, source):
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("Символическая ссылка в пути установки: " + str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".mice-new")
    if temporary.exists() or temporary.is_symlink():
        raise ValueError("Временный путь уже занят: " + str(temporary))
    shutil.copy2(source, temporary)
    os.replace(str(temporary), str(path))


def migrate_if_needed(directory, project, root):
    base = bundle.compose(directory, project)
    command = base + ["run", "--rm", "--no-deps", "--pull", "never", "-T", "migrate", "python", "manage.py"]
    # Parse machine-independent Django output: an empty migration plan contains no operation lines.
    plan_output = bundle.capture(command + ["migrate", "--plan", "--noinput"])
    needed = "[ ]" in bundle.capture(command + ["showmigrations", "--plan"])
    if needed or not (root / 'database.dump').exists():
        backup = root / "database.dump"
        if not backup.exists():
            with backup.open("xb") as stream:
                backup.chmod(0o600)
                bundle.run(base + ["exec", "-T", "db", "sh", "-c",
                    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc'], stdout=stream)
    if needed:
        bundle.run(command + ["migrate", "--noinput"])
    bundle.run(command + ["repair_model_artifacts"])
    return plan_output


def apply_update(directory, project, root, stage, manifest, prepared, state):
    def phase(name, action):
        if name in state["done"]:
            return
        if state.get("in_progress") == "migrations":
            raise ValueError("Миграция прервана: проверьте БД и резервную копию; автоматический повтор запрещён")
        state.update(phase=name, in_progress=name)
        write_state(root, state)
        print("Обновление: " + name, flush=True)
        action()
        state["done"].append(name)
        state.pop("in_progress", None)
        write_state(root, state)
    phase("backup", lambda: backup_files(directory, root, manifest))
    def load_images():
        if manifest["delta"]["images"]:
            bundle.run(["docker", "load", "-i", stage / "images.tar"])
        for tag in manifest["delta"]["images"]:
            if not same_image(image_identity(bundle.inspect("image", tag)), manifest["target"]["images"][tag]):
                raise ValueError("Загружен неожиданный образ: " + tag)
    phase("images", load_images)
    def files():
        for relative in manifest["delta"]["files"]:
            if relative != "compose.yaml":
                replace_file(directory / relative, stage / "files" / relative)
                if relative.endswith('.sh'):
                    (directory / relative).chmod(0o700)
        (root / "merged.yaml").write_text(prepared["compose"])
        (root / "merged.env").write_text(prepared["env"])
        (root / "merged.env").chmod(0o600)
        replace_file(directory / "compose.yaml", root / "merged.yaml")
        replace_file(directory / ".env", root / "merged.env")
    phase("files", files)
    runtime_changed = any(tag.startswith("mice-runtime:") for tag in manifest["delta"]["images"])
    if runtime_changed:
        phase("migrations", lambda: migrate_if_needed(directory, project, root))
    def services():
        _, batches = bundle.installation_plan(prepared["active"], ["*"])
        base = bundle.compose(directory, project)
        for batch in batches:
            names = [name for name in batch if name in prepared["services"] and name != "migrate"]
            names = [name for name in names if 'service:' + name not in state['done']]
            if names:
                bundle.run(base + ["up", "-d", "--no-deps", "--no-build", "--pull", "never", *names])
                bundle.wait_services(project, names)
                state['done'].extend('service:' + name for name in names)
                write_state(root, state)
    phase("services", services)
    bundle.wait_services(project, [name for name in prepared["services"] if name != "migrate"])
    (root.parent / "compose-base.yaml").write_text(prepared["incoming"])
    state.update(result="success", phase="complete", release=manifest["target"]["release"],
                 components={tag: manifest["target"]["images"][tag]["revision"]
                             for tag in manifest["target"]["images"]})
    state["history"].append({"release": state["release"], "result": "success",
                             "at": datetime.datetime.now(datetime.timezone.utc).isoformat()})
    write_state(root, state)
    installed = inventory(directory, project)
    state['inventory'] = installed
    write_state(root, state)
    bundle.private_json(root.parent / "installed.json", installed)
    try:
        publish_status(directory, project, state)
    except subprocess.CalledProcessError:
        print('Предупреждение: статус сохранён на диске, публикация в Web не удалась', flush=True)


def update(directory, project, package=None, check=False, resume=False, key=None):
    with update_lock(directory) as store:
        journal = store / "current.json"
        if resume:
            if not journal.is_file():
                raise ValueError("Нет прерванного обновления")
            root = store / json.loads(journal.read_text())["id"]
            state = json.loads((root / "journal.json").read_text())
            if state["result"] == "success":
                print("Обновление уже завершено")
                return
            if state["project"] != project:
                raise ValueError("Проект не соответствует журналу")
            stage = root / "payload"
            manifest = verify_package(stage, key)
            prepared = json.loads((root / "prepared.json").read_text())
            if 'files' in state['done']:
                if (directory / '.env').read_text() != prepared['env'] or (directory / 'compose.yaml').read_text() != prepared['compose']:
                    raise ValueError('Настройки изменились после прерывания; продолжение запрещено')
        else:
            if journal.exists():
                old = store / json.loads(journal.read_text())["id"] / "journal.json"
                if json.loads(old.read_text())["result"] != "success":
                    raise ValueError("Предыдущее обновление не завершено: используйте --resume")
            with tempfile.TemporaryDirectory(prefix=".mice-check-", dir=store) as name:
                stage = Path(name)
                unpack(package, stage)
                manifest = verify_package(stage, key)
                prepared = preflight(directory, project, stage, manifest)
                if check:
                    print("Проверка успешна; установка не изменена. Сервисы: " + ", ".join(prepared["services"]))
                    return
                identifier = fingerprint(manifest)
                root = store / identifier
                root.mkdir(mode=0o700)
                shutil.copytree(stage, root / "payload", ignore=shutil.ignore_patterns('candidate.yaml', 'candidate.env'))
                stage = root / "payload"
            history = []
            if journal.exists():
                previous = store / json.loads(journal.read_text())["id"] / 'journal.json'
                history = json.loads(previous.read_text()).get('history', [])
            state = {"project": project, "done": [], "result": "running", "history": history, "phase": "prepared"}
            bundle.private_json(root / "prepared.json", prepared)
            write_state(root, state)
            bundle.private_json(journal, {"id": identifier})
        try:
            apply_update(directory, project, root, stage, manifest, prepared, state)
        except Exception as error:
            state.update(result="failed", error=str(error))
            state['history'].append({'release': manifest['target']['release'], 'result': 'failed',
                                     'at': datetime.datetime.now(datetime.timezone.utc).isoformat()})
            write_state(root, state)
            try:
                publish_status(directory, project, state)
            except Exception:
                pass
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=bundle.HERE)
    parser.add_argument("--project", default="mice")
    parser.add_argument("--inventory", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--export", type=Path, dest="baseline")
    parser.add_argument("--output", type=Path, default=Path("MICE-update.tar.gz"))
    parser.add_argument("--signing-key", type=Path)
    parser.add_argument("--trusted-key", type=Path)
    parser.add_argument("package", nargs="?", type=Path)
    args = parser.parse_args()
    args.directory = args.directory.resolve()
    os.umask(0o077)
    try:
        if args.inventory:
            print(json.dumps(inventory(args.directory, args.project), ensure_ascii=False, indent=2))
        elif args.status:
            current = args.directory / STATE / "current.json"
            result = json.loads((current.parent / json.loads(current.read_text())["id"] / "journal.json").read_text()) if current.exists() else {"result": "Обновления ещё не выполнялись"}
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.baseline:
            signing_key = args.signing_key or Path(os.environ.get("MICE_UPDATE_SIGNING_KEY", "/nonexistent"))
            if not signing_key.is_file():
                raise ValueError("Укажите --signing-key или MICE_UPDATE_SIGNING_KEY: неподписанные пакеты запрещены")
            export_update(args.directory, args.project, args.baseline, args.output.resolve(), signing_key)
        elif args.package or args.resume:
            if not args.check and os.geteuid() != 0:
                raise ValueError('Применение обновления требует root для сохранения прав файлов')
            key = args.trusted_key or args.directory / STATE / "trusted-update.pem"
            update(args.directory, args.project, args.package, args.check, args.resume, key)
        else:
            parser.error("Укажите архив, --inventory, --resume или --status")
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, tarfile.TarError) as error:
        parser.exit(1, "Ошибка обновления: %s\n" % error)


if __name__ == "__main__":
    main()
