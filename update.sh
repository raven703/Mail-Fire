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

# Embedded copy of the shared release helper keeps update.sh self-contained on old hosts.
# tests/test_release_version.py checks that this copy matches the repository helper.
import types
release_version = types.ModuleType("release_version")
exec(compile("\"\"\"Calendar release manifests and verified installation records (Python 3.7+).\"\"\"\nimport argparse\nfrom datetime import date\nimport json\nimport os\nfrom pathlib import Path\nimport re\nimport subprocess\nimport tempfile\n\nCOMPONENTS = (\"runtime\", \"nginx\", \"parser\", \"ocr\", \"surya\", \"semantic\", \"neural\", \"training\")\nRECORD = \"/mice-metrics/installed-release.json\"\nPENDING = \"/mice-metrics/pending-release.json\"\nREVISION = re.compile(r\"[0-9a-f]{40,64}\")\nIMAGE_ID = re.compile(r\"sha256:[0-9a-f]{64}\")\n\n\ndef version_key(value):\n    if not isinstance(value, str) or not re.fullmatch(r\"[0-9]{4}\\.[0-9]{2}\\.[0-9]{2}\\.[1-9][0-9]*\", value):\n        raise ValueError(\"Invalid calendar release version\")\n    y, m, d, n = map(int, value.split(\".\"))\n    date(y, m, d)\n    return y, m, d, n\n\n\ndef validate(record):\n    version_key(record[\"release\"])\n    if not REVISION.fullmatch(record[\"revision\"]):\n        raise ValueError(\"Invalid release Git revision\")\n    rows = record[\"images\"]\n    if not isinstance(rows, list) or not rows:\n        raise ValueError(\"Empty release image manifest\")\n    seen = set()\n    for row in rows:\n        component = row[\"component\"]\n        if component not in COMPONENTS or component in seen:\n            raise ValueError(\"Unknown or duplicate release component\")\n        seen.add(component)\n        if not re.fullmatch(\"mice-\" + component + \":[0-9a-f]{12}\", row[\"tag\"]):\n            raise ValueError(\"Invalid release image tag\")\n        if not IMAGE_ID.fullmatch(row[\"id\"]):\n            raise ValueError(\"Invalid release image ID\")\n    return record\n\n\ndef require_complete(record):\n    validate(record)\n    if {r[\"component\"] for r in record[\"images\"]} != set(COMPONENTS):\n        raise ValueError(\"A complete release requires all eight application images; run ./build.sh\")\n    return record\n\n\ndef read(path):\n    return validate(json.loads(Path(path).read_text()))\n\n\ndef capture(*args):\n    return subprocess.check_output([str(a) for a in args], text=True).strip()\n\n\ndef build_record(path, revision, version, rows):\n    record = validate({\"release\": version.strip(), \"revision\": revision.strip(),\n                       \"images\": [{k: row[k] for k in (\"component\", \"tag\", \"id\")} for row in rows\n                                  if row[\"component\"] in COMPONENTS]})\n    atomic_json(path, record)\n    return record\n\n\ndef atomic_json(path, record):\n    path = Path(path)\n    with tempfile.NamedTemporaryFile(mode=\"w\", dir=str(path.parent), delete=False) as f:\n        name = f.name\n        try:\n            json.dump(record, f, ensure_ascii=False, indent=2)\n            f.write(\"\\n\")\n            f.flush()\n            os.fsync(f.fileno())\n            os.chmod(name, 0o600)\n            os.replace(name, str(path))\n        finally:\n            if os.path.exists(name):\n                os.unlink(name)\n\n\ndef check_upgrade(previous, candidate):\n    require_complete(candidate)\n    if previous is None:\n        return\n    require_complete(previous)\n    if version_key(candidate[\"release\"]) < version_key(previous[\"release\"]):\n        raise ValueError(\"Release downgrade is forbidden\")\n    if candidate[\"release\"] == previous[\"release\"] and candidate[\"revision\"] != previous[\"revision\"]:\n        raise ValueError(\"Different Git revision uses the installed release number; increase VERSION\")\n\n\ndef compose_config(base, all_profiles=False):\n    return json.loads(capture(*base, *([\"--profile\", \"*\"] if all_profiles else []),\n                              \"config\", \"--format\", \"json\"))\n\n\ndef component_for(tag):\n    match = re.fullmatch(r\"mice-([a-z]+):[0-9a-f]{12}\", tag)\n    return match[1] if match and match[1] in COMPONENTS else None\n\n\ndef verify_config(record, config):\n    require_complete(record)\n    expected = {r[\"component\"]: r for r in record[\"images\"]}\n    required = {\"web\": \"runtime\", \"migrate\": \"runtime\", \"frontend\": \"nginx\"}\n    for name, component in required.items():\n        if config[\"services\"].get(name, {}).get(\"image\") != expected[component][\"tag\"]:\n            raise ValueError(\"Service \" + name + \" does not match the release image tag\")\n    for name, spec in config[\"services\"].items():\n        tag = spec[\"image\"]\n        component = component_for(tag)\n        if (component and expected[component][\"tag\"] != tag) or (not component and any(\n                tag.startswith(\"mice-\" + c + \":\") for c in COMPONENTS)):\n            raise ValueError(\"Service \" + name + \" does not match the release image tag\")\n    for row in expected.values():\n        actual = capture(\"docker\", \"image\", \"inspect\", row[\"tag\"], \"--format\", \"{{.Id}}\")\n        if actual != row[\"id\"]:\n            raise ValueError(\"Release image ID mismatch: \" + row[\"tag\"])\n\n\ndef inspect_services(base, record, config):\n    \"\"\"Snapshot exact Docker IDs, without giving web access to the Docker socket.\"\"\"\n    expected = {r[\"component\"]: r for r in record[\"images\"]}\n    services = []\n    for name, spec in sorted(config[\"services\"].items()):\n        component = component_for(spec[\"image\"])\n        if not component:\n            continue\n        row = expected[component]\n        ids = capture(*base, \"ps\", \"-a\", \"-q\", name).splitlines()\n        containers = json.loads(capture(\"docker\", \"inspect\", *ids)) if ids else []\n        containers = [c for c in containers if\n                      (c[\"Config\"].get(\"Labels\") or {}).get(\"com.docker.compose.oneoff\", \"\").lower() != \"true\"]\n        active = [c for c in containers if c[\"State\"][\"Running\"] or name == \"migrate\"]\n        actual = sorted({c[\"Image\"] for c in active})\n        good = bool(active) and actual == [row[\"id\"]] and all(\n            (c[\"State\"][\"Status\"] == \"exited\" and c[\"State\"][\"ExitCode\"] == 0) if name == \"migrate\"\n            else c[\"State\"][\"Running\"] and c[\"State\"].get(\"Health\", {}).get(\"Status\", \"healthy\") == \"healthy\"\n            for c in active)\n        services.append({\"service\": name, \"component\": component, \"tag\": row[\"tag\"],\n                         \"expected_id\": row[\"id\"], \"actual_ids\": actual,\n                         \"status\": \"match\" if good else \"mismatch\" if active else \"not_running\"})\n    return services\n\n\ndef read_shared(base, path):\n    result = subprocess.run([*map(str, base), \"exec\", \"-T\", \"web\", \"python\", \"-c\",\n                             \"from pathlib import Path; import sys; p=Path(sys.argv[1]); \"\n                             \"print(p.read_text() if p.exists() else '')\", path],\n                            stdout=subprocess.PIPE, text=True, check=True)\n    return validate(json.loads(result.stdout)) if result.stdout.strip() else None\n\n\ndef installed(base):\n    return read_shared(base, RECORD)\n\n\ndef write_shared(base, record, path, clear_pending=False):\n    code = (\"import os,sys,tempfile; \"\n            \"fd,p=tempfile.mkstemp(prefix='.release-',dir='/mice-metrics'); \"\n            \"f=os.fdopen(fd,'w'); f.write(sys.stdin.read()); f.close(); \"\n            \"os.chmod(p,0o644); os.replace(p,sys.argv[1]); \"\n            \"os.unlink(sys.argv[2]) if len(sys.argv)>2 and os.path.exists(sys.argv[2]) else None\")\n    config = compose_config(base)\n    volume = config[\"volumes\"][\"resources\"][\"name\"]\n    # Confirm the existing web container actually mounts this named volume.\n    ids = capture(*base, \"ps\", \"-q\", \"web\").splitlines()\n    if len(ids) != 1:\n        raise ValueError(\"Expected one running web container\")\n    web = json.loads(capture(\"docker\", \"inspect\", ids[0]))[0]\n    if not any(m[\"Type\"] == \"volume\" and m[\"Name\"] == volume\n               and m[\"Destination\"] == \"/mice-metrics\" for m in web[\"Mounts\"]):\n        raise ValueError(\"Web metrics volume does not match Compose\")\n    capture(\"docker\", \"volume\", \"inspect\", volume)\n    # A short-lived host-side helper writes the record, not the web process.\n    # This works even when the hardened web container has no DAC capabilities.\n    subprocess.run([\"docker\", \"run\", \"--rm\", \"-i\", \"--pull=never\", \"--network=none\",\n                    \"--read-only\", \"--cap-drop\", \"ALL\", \"--cap-add\", \"DAC_OVERRIDE\",\n                    \"--security-opt\", \"no-new-privileges:true\", \"--user\", \"0\",\n                    \"-v\", volume + \":/mice-metrics\", \"--entrypoint\", \"python\", web[\"Image\"],\n                    \"-c\", code, path, *([PENDING] if clear_pending else [])],\n                   input=json.dumps(record, ensure_ascii=False) + \"\\n\", text=True, check=True)\n\n\ndef mark_pending(base, record):\n    require_complete(record)\n    write_shared(base, record, PENDING)\n\n\ndef publish(base, record):\n    verify_config(record, compose_config(base, all_profiles=True))\n    services = inspect_services(base, record, compose_config(base))\n    mismatches = [s[\"service\"] for s in services if s[\"status\"] != \"match\"]\n    if mismatches:\n        raise ValueError(\"Release not confirmed; services not ready or mismatched: \" + \", \".join(mismatches))\n    snapshot = dict(record, services=services)\n    # A host-side Docker inspection is authoritative only at this instant.\n    from datetime import datetime, timezone\n    snapshot[\"verified_at\"] = datetime.now(timezone.utc).isoformat()\n    write_shared(base, snapshot, RECORD, clear_pending=True)\n    print(\"MICE \" + record[\"release\"] + \" (\" + record[\"revision\"][:12] + \") — проверено\")\n\n\ndef main():\n    parser = argparse.ArgumentParser(description=__doc__)\n    parser.add_argument(\"action\", choices=(\"build\", \"check\", \"pending\", \"publish\", \"show\"))\n    parser.add_argument(\"manifest\", nargs=\"?\")\n    args = parser.parse_args()\n    base = [\"docker\", \"compose\"]\n    if args.action == \"build\":\n        revision = capture(\"git\", \"rev-parse\", \"HEAD\")\n        version = capture(\"git\", \"show\", \"HEAD:VERSION\")\n        path = Path(args.manifest)\n        build_record(path.parent / \"release.json\", revision, version, json.loads(path.read_text()))\n    elif args.action == \"show\":\n        record = installed(base)\n        pending = read_shared(base, PENDING)\n        if record:\n            record = dict(record, current_services=inspect_services(base, record, compose_config(base)))\n        print(json.dumps({\"installed\": record, \"pending\": pending}, ensure_ascii=False, indent=2))\n    else:\n        record = require_complete(read(args.manifest))\n        if record[\"revision\"] != capture(\"git\", \"rev-parse\", \"HEAD\") or record[\"release\"] != capture(\"git\", \"show\", \"HEAD:VERSION\"):\n            raise ValueError(\"Release manifest is not for current HEAD\")\n        if args.action == \"check\":\n            check_upgrade(installed(base), record)\n        elif args.action == \"pending\":\n            mark_pending(base, record)\n        else:\n            publish(base, record)\n\n\nif __name__ == \"__main__\":\n    try:\n        main()\n    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:\n        raise SystemExit(\"Ошибка версии MICE: \" + str(error))\n", "release_version.py", "exec"), release_version.__dict__)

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

def check_rows(rows):
    if not isinstance(rows, list) or len(rows) != len(COMPONENTS):
        raise ValueError("Требуется полный набор восьми прикладных образов")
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
    return result

def verify_image(row):
    info = inspect(row["tag"])
    if info["Id"] != row["id"]:
        raise ValueError("Не совпадает ID образа: " + row["tag"])
    if info.get("Os") != "linux" or info.get("Architecture") != "amd64":
        raise ValueError("Требуется linux/amd64: " + row["tag"])
    if len(info["RootFS"]["Layers"]) > 100:
        raise ValueError("Превышен лимит слоёв: " + row["tag"])
    labels = info["Config"].get("Labels") or {}
    if labels.get("mice.component") != row["component"]:
        raise ValueError("Не совпадает компонент образа: " + row["tag"])
    if not labels.get("org.opencontainers.image.revision", "").startswith(row["tag"].rsplit(":", 1)[1]):
        raise ValueError("Не совпадает ревизия образа: " + row["tag"])

def verify_saved(path, rows):
    expected = {r["tag"]: r["id"] for r in rows.values()}
    actual = {}
    with tarfile.open(str(path), "r:") as archive:
        manifest = json.load(archive.extractfile("manifest.json"))
        for entry in manifest:
            if len(entry["Layers"]) > 100:
                raise ValueError("Превышен лимит слоёв в images.tar")
            config = archive.extractfile(entry["Config"]).read()
            image_id = "sha256:" + hashlib.sha256(config).hexdigest()
            for tag in entry.get("RepoTags") or []:
                if tag.startswith("docker.io/library/"):
                    tag = tag[len("docker.io/library/"):]
                elif tag.startswith("docker.io/"):
                    tag = tag[len("docker.io/"):]
                if tag in actual:
                    raise ValueError("Повторяющийся тег: " + tag)
                actual[tag] = image_id
    if actual != expected:
        raise ValueError("Содержимое images.tar не соответствует манифесту")

def prepare(output):
    rev = capture("git", "rev-parse", "--short=12", "HEAD")
    if not REV.fullmatch(rev):
        raise ValueError("Неизвестная ревизия Git")
    source = Path(".ml-performance/main-build-" + rev + "/images.json")
    if not source.is_file():
        raise ValueError("Нет актуального манифеста сборки. Выполните ./build.sh")
    rows = check_rows(json.loads(source.read_text()))
    release = release_version.require_complete(release_version.read(source.parent / "release.json"))
    if release["revision"] != capture("git", "rev-parse", "HEAD") or release["release"] != capture("git", "show", "HEAD:VERSION"):
        raise ValueError("Манифест релиза не соответствует HEAD")
    if check_rows(release["images"]) != rows:
        raise ValueError("Манифесты сборки и релиза различаются")
    for row in rows.values():
        verify_image(row)
    dest = Path(output or ("MICE-update-" + release["release"] + ".tar.gz")).resolve()
    if dest.exists():
        raise ValueError("Архив уже существует: " + str(dest))
    with tempfile.TemporaryDirectory(prefix=".mice-update-", dir=str(dest.parent)) as tmp:
        tmp = Path(tmp)
        images = tmp / "images.tar"
        run("docker", "save", "-o", images, *[r["tag"] for r in rows.values()])
        verify_saved(images, rows)
        for row in rows.values():
            verify_image(row)
        manifest = {"version": 2, "revision": rev, "release": release, "images": list(rows.values()),
                    "images_sha256": digest(images)}
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        part = tmp / "package.tar.gz"
        with tarfile.open(str(part), "w:gz") as archive:
            for name in sorted(FILES):
                archive.add(str(tmp / name), arcname=name, recursive=False)
        # Atomic publication without overwriting an existing archive.
        os.link(str(part), str(dest))
    print("Архив обновления: " + str(dest))
    print("SHA256: " + digest(dest))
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
    if manifest["version"] != 2 or not REV.fullmatch(manifest["revision"]):
        raise ValueError("Неподдерживаемый формат обновления")
    rows = check_rows(manifest["images"])
    release = release_version.require_complete(manifest["release"])
    if release["revision"][:12] != manifest["revision"] or check_rows(release["images"]) != rows:
        raise ValueError("Манифест релиза не соответствует образам")
    if digest(directory / "images.tar") != manifest["images_sha256"]:
        raise ValueError("Повреждён images.tar")
    verify_saved(directory / "images.tar", rows)
    return rows, release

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
            rows, release = unpack(package, directory)
            base = compose()
            previous = release_version.installed(base)
            release_version.check_upgrade(previous, release)
            print("Версия: " + (previous["release"] if previous else "без номера") + " -> " + release["release"])
            old = resolved(base)
            cfg, env = candidate_files(old, rows, directory)
            candidate = compose(cfg, env)
            verify_config(old, resolved(candidate), rows)
            # Do not silently overwrite an existing image tag.
            local = set(capture("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines())
            for row in rows.values():
                if row["tag"] in local and inspect(row["tag"])["Id"] != row["id"]:
                    raise ValueError("Конфликт локального тега: " + row["tag"])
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
                verify_image(row)
            check_migration_direction(candidate)
            backup = Path(tempfile.mkdtemp(prefix="backup-", dir=str(state))).resolve()
            for name in (".env", "compose.yaml", "compose.override.yaml"):
                if Path(name).is_file():
                    shutil.copy2(name, str(backup / name))
            shutil.copy2(str(cfg), str(backup / "candidate.compose.yaml"))
            shutil.copy2(str(env), str(backup / "candidate.env"))
            (backup / "running.json").write_text(json.dumps(app))
            (backup / "previous-release.json").write_text(json.dumps(previous))
            (backup / "target-release.json").write_text(json.dumps(release))
            (backup / "database-identity.json").write_text(json.dumps(db_identity))
            pending.write_text(str(backup) + "\n")
            release_version.mark_pending(base, release)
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
            release_version.publish(base, release)
            pending.unlink()
            print("Обновление завершено. БД и настройки сохранены. Резервная копия: " + str(backup))

def main():
    parser = argparse.ArgumentParser(description="Офлайн-обновление прикладных образов MICE")
    parser.add_argument("archive", nargs="?")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if args.status:
        base = compose()
        record = release_version.installed(base)
        pending = release_version.read_shared(base, release_version.PENDING)
        if record:
            record = dict(record, current_services=release_version.inspect_services(
                base, record, release_version.compose_config(base)))
        print(json.dumps({"installed": record, "pending": pending}, ensure_ascii=False, indent=2))
    elif args.prepare:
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
        print("Если обновление началось, проверьте .mice-update/in-progress и резервную копию. Автоматический откат БД не выполняется.", file=sys.stderr)
        sys.exit(1)
PY
