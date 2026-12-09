#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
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
PROTECTED = {"db", "rabbitmq", "converter"}
ID = re.compile(r"sha256:[0-9a-f]{64}")
REV = re.compile(r"[0-9a-f]{12}")
FILES = {"manifest.json", "images.tar"}

# Host-side release tools do not change the already built application images.
# Keep runtime scripts such as scripts/native_resource_probe.sh out of this list.
RELEASE_FILES = {
    "VERSION", "AGENTS.md", "README.md", "build.sh", "deploy.sh", "clean-images.sh",
    "prepare-update.sh", "update.sh", "export.sh", "export-deployment.sh",
    "install.sh", "install-deployment.sh", "transfer-install",
    "scripts/build_offline_images.py", "scripts/deployment_bundle.py",
    "scripts/deployment_database.py", "scripts/apply_import_update.py",
    "scripts/recover_offline_seed.py",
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
                image_id = entry["digest"]
                if tag in described or not ID.fullmatch(image_id):
                    raise ValueError("Некорректная запись OCI для " + tag)
                raw = archive.extractfile(archive_member(archive, blob_path(image_id), tag)).read()
                if "sha256:" + hashlib.sha256(raw).hexdigest() != image_id:
                    raise ValueError("Не совпадает контрольная сумма манифеста OCI для " + tag)
                try:
                    descriptor = json.loads(raw)
                    config_id = descriptor["config"]["digest"]
                    oci_layers = [blob_path(layer["digest"]) for layer in descriptor["layers"]]
                except (ValueError, KeyError, TypeError) as exc:
                    raise ValueError(f"{tag}: повреждён манифест OCI {image_id}") from exc
                if config_id != configs[tag]:
                    raise ValueError(f"{tag}: OCI указывает конфигурацию {config_id}, Docker указывает {configs[tag]}")
                if oci_layers != layers[tag]:
                    raise ValueError(f"{tag}: порядок или состав слоёв OCI не совпадает с manifest.json")
                described.add(tag)
                identities[tag].add(image_id)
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

def select_build():
    history = capture("git", "rev-list", "--first-parent", "HEAD").splitlines()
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

def prepare(output):
    rev, rows = select_build()
    version = capture("git", "show", rev + ":VERSION")
    print(f"Выбрана сборка MICE {version} · ревизия {rev}", flush=True)
    print("[1/5] Проверка образов", flush=True)
    for row in rows.values():
        verify_image(row)
    dest = Path(output or ("MICE-update-" + version + ".tar.gz")).resolve()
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
        manifest = {"version": 1, "revision": rev, "images": list(rows.values()),
                    "images_sha256": digest(images)}
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        part = tmp / "package.tar.gz"
        print("[4/5] Сжатие пакета обновления", flush=True)
        with tarfile.open(str(part), "w:gz") as archive:
            for name in sorted(FILES):
                archive.add(str(tmp / name), arcname=name, recursive=False)
        print("[5/5] Расчёт SHA-256 пакета", flush=True)
        package_hash = digest(part)
        # Atomic publication without overwriting an existing archive.
        os.link(str(part), str(dest))
    print("Архив обновления: " + str(dest))
    print("SHA256: " + package_hash)
    print("Перенесите архив и update.sh на целевой хост.")

def unpack(package, directory):
    seen = set()
    with tarfile.open(str(package), "r:gz") as archive:
        for member in archive:
            if member.name not in FILES or member.name in seen or not member.isfile():
                raise ValueError("Недопустимый файл в архиве: " + member.name)
            seen.add(member.name)
            with archive.extractfile(member) as source, (directory / member.name).open("wb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
    if seen != FILES:
        raise ValueError("Неполный архив обновления")
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["version"] != 1 or not REV.fullmatch(manifest["revision"]):
        raise ValueError("Неподдерживаемый формат обновления")
    rows = check_rows(manifest["images"])
    if digest(directory / "images.tar") != manifest["images_sha256"]:
        raise ValueError("Повреждён images.tar")
    identities = verify_saved(directory / "images.tar", rows)
    return rows, identities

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

def candidate_files(old, rows, directory):
    # The production exporter writes Compose JSON; retain every non-image field.
    source = Path("compose.yaml").read_text()
    try:
        doc = json.loads(source)
    except ValueError:
        # Source checkout YAML uses revision variables. Do not rewrite YAML
        # or guess its syntax: the effective-config check below is mandatory.
        pass
    else:
        for name, spec in doc["services"].items():
            c = component(old["services"][name]["image"])
            if c and name not in PROTECTED and component(spec.get("image", "")) == c:
                spec["image"] = rows[c]["tag"]
        source = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    config = directory / "candidate.compose.yaml"
    config.write_text(source)
    updates = {"MICE_" + c.upper() + "_REVISION": row["tag"].rsplit(":", 1)[1]
               for c, row in rows.items()}
    updates["MICE_WEB_REVISION"] = updates["MICE_RUNTIME_REVISION"]
    lines = []
    for line in Path(".env").read_text().splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if not match or match[1] not in updates:
            lines.append(line)
    lines += [key + "=" + value for key, value in updates.items()]
    env = directory / "candidate.env"
    env.write_text("\n".join(lines) + "\n")
    return config, env

def verify_config(old, new, rows):
    expected = copy.deepcopy(old)
    for name, spec in expected["services"].items():
        c = component(spec["image"])
        if c and name not in PROTECTED:
            spec["image"] = rows[c]["tag"]
    if new != expected:
        raise ValueError("Новая конфигурация меняет не только прикладные образы. Обновление запрещено.")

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
            run(*base, "up", "-d", "--no-deps", "--no-build", "--pull", "never", service)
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
    run(*base, "run", "--rm", "-T", "--no-deps", "--pull", "never",
        "--entrypoint", "python", "web", "manage.py", "shell", "-c", code)
    run(*base, "run", "--rm", "-T", "--no-deps", "--pull", "never",
        "--entrypoint", "python", "web", "manage.py", "migrate", "--plan")

def apply(package, yes):
    if not Path(".env").is_file() or not Path("compose.yaml").is_file():
        raise ValueError("Запустите update.sh из каталога существующей установки MICE")
    state = Path(".mice-update")
    state.mkdir(exist_ok=True, mode=0o700)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = state / "in-progress"
        if pending.exists():
            raise ValueError("Предыдущее обновление не завершено: " + pending.read_text())
        with tempfile.TemporaryDirectory(prefix="payload-", dir=str(state)) as tmp:
            directory = Path(tmp).resolve()
            rows, identities = unpack(package, directory)
            base = compose()
            old = resolved(base)
            cfg, env = candidate_files(old, rows, directory)
            candidate = compose(cfg, env)
            verify_config(old, resolved(candidate), rows)
            # Do not silently overwrite an existing image tag.
            local = set(capture("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines())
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
            print("Обновление существующей БД, без импорта данных из WSL.")
            print("Будут временно остановлены: " + ", ".join(app))
            if not yes and input("Продолжить? [y/N]: ").strip().lower() not in ("y", "yes", "да"):
                return
            run("docker", "load", "-i", directory / "images.tar")
            for row in rows.values():
                verify_image(row, identities[row["tag"]])
            check_migration_direction(candidate)
            backup = Path(tempfile.mkdtemp(prefix="backup-", dir=str(state))).resolve()
            for name in (".env", "compose.yaml", "compose.override.yaml"):
                if Path(name).is_file():
                    shutil.copy2(name, str(backup / name))
            shutil.copy2(str(cfg), str(backup / "candidate.compose.yaml"))
            shutil.copy2(str(env), str(backup / "candidate.env"))
            (backup / "running.json").write_text(json.dumps(app))
            (backup / "database-identity.json").write_text(json.dumps(db_identity))
            pending.write_text(str(backup) + "\n")
            print("Резервная копия: " + str(backup), flush=True)
            # First stop ingress, then workers and the rest of the application.
            for name in [n for n in ("frontend", "smtp", "directory-import", "web") if n in app] + [n for n in app if n not in ("frontend", "smtp", "directory-import", "web")]:
                run(*base, "stop", "-t", "60", name)
            with (backup / "database.dump").open("wb") as dump:
                run(*base, "exec", "-T", "db", "sh", "-c",
                    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc', stdout=dump)
            if not (backup / "database.dump").stat().st_size:
                raise ValueError("Пустая резервная копия")
            with (backup / "database.dump").open("rb") as dump:
                run(*base, "exec", "-T", "db", "pg_restore", "-f", "/dev/null", stdin=dump)
            (backup / "database.sha256").write_text(digest(backup / "database.dump") + "\n")
            run(*candidate, "up", "--no-deps", "--no-build", "--pull", "never",
                "--force-recreate", "--exit-code-from", "migrate", "migrate")
            run(*candidate, "run", "--rm", "-T", "--no-deps", "--pull", "never",
                "--entrypoint", "python", "web", "manage.py", "migrate", "--check")
            # Preserve the original Compose topology and dotenv settings.
            for src, dst in ((cfg, Path("compose.yaml")), (env, Path(".env"))):
                if src.read_bytes() == dst.read_bytes():
                    continue
                fd, temp = tempfile.mkstemp(prefix=".mice-config-", dir=".")
                os.close(fd)
                shutil.copy2(str(src), temp)
                os.chmod(temp, 0o600)
                os.replace(temp, str(dst))
            verify_config(old, resolved(base), rows)
            if database_identity(base, old) != db_identity:
                raise ValueError("Контейнер или том PostgreSQL изменился")
            # Start each service in dependency order, serially on Astra.
            waiting = set(app)
            while waiting:
                ready = [n for n in sorted(waiting) if not
                         (set(old["services"][n].get("depends_on", {})) & waiting)]
                if not ready:
                    raise ValueError("Циклические зависимости")
                for name in ready:
                    health(base, name)
                    waiting.remove(name)
            run(*base, "exec", "-T", "web", "python", "-c",
                "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=10).read()")
            if database_identity(base, old) != db_identity:
                raise ValueError("Контейнер или том PostgreSQL изменился")
            pending.unlink()
            print("Обновление завершено. БД и настройки сохранены. Резервная копия: " + str(backup))

def main():
    parser = argparse.ArgumentParser(description="Офлайн-обновление прикладных образов MICE")
    parser.add_argument("archive", nargs="?")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if args.prepare:
        prepare(args.output)
    elif args.archive:
        apply(Path(args.archive).resolve(), args.yes)
    else:
        parser.error("Укажите архив обновления")
if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, EOFError, subprocess.CalledProcessError, tarfile.TarError) as error:
        print("Ошибка обновления: " + str(error), file=sys.stderr)
        if "--prepare" not in sys.argv[1:]:
            print("Если обновление началось, проверьте .mice-update/in-progress и резервную копию. Автоматический откат БД не выполняется.", file=sys.stderr)
        sys.exit(1)
PY
