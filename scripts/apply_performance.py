#!/usr/bin/env python3
"""Optional host-only one-shot applier; no Docker socket in any container."""
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KEYS = ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB")
PROTECTED = {"db", "rabbitmq", "converter", "migrate", "frontend"}
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".mice-update"
ENV = ROOT / ".env"
COMPOSE = ROOT / "compose.yaml"


def run(*args, capture=False, input=None, timeout=None):
    return subprocess.run([str(x) for x in args], check=True, text=True, input=input,
                          stdout=subprocess.PIPE if capture else None, timeout=timeout).stdout


def base(env=ENV, compose=COMPOSE):
    args = ["docker", "compose", "--ansi", "never", "--project-directory", ROOT,
            "--env-file", env, "-f", compose]
    override = ROOT / "compose.override.yaml"
    if override.is_file():
        args.extend(("-f", override))
    return args


def db(sql):
    return run(*base(), "exec", "-T", "db", "sh", "-c",
               'exec psql -X -Atq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
               input=sql + "\n", capture=True, timeout=30).strip()


def literal(value):
    # All callers use fixed keys and validated typed values, never SQL from UI.
    return "'" + json.dumps(value, ensure_ascii=True).replace("'", "''") + "'::jsonb"


def status(task, state, **extra):
    value = {"id": task["id"], "state": state, "values": task["values"], **extra}
    db("UPDATE settings SET value=" + literal(value) +
       " WHERE key='performance_apply' AND value->>'id'='" + task["id"] + "';")


def validate(values):
    if not isinstance(values, dict) or set(values) != set(KEYS):
        raise ValueError("Invalid performance request keys")
    flag, analysis, parser, memory = (values[k] for k in KEYS)
    if type(flag) is not bool or any(type(v) is not int for v in (analysis, parser, memory)):
        raise ValueError("Invalid performance request types")
    if not (1 <= analysis <= 32 and 1 <= parser <= 32 and 512 <= memory <= 2048):
        raise ValueError("Invalid performance request limits")
    if flag and (analysis > parser or parser * memory > 2048):
        raise ValueError("Unsafe unified analysis settings")
    return {k: str(values[k]).lower() for k in KEYS}


def config(args):
    return json.loads(run(*args, "--profile", "*", "config", "--format", "json", capture=True))


def candidate(backup, values):
    env = backup / "candidate.env"
    lines = ENV.read_text().splitlines(keepends=True)
    pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
    text = "".join(line for line in lines if not (pattern.match(line) and pattern.match(line)[1] in values))
    if text and not text.endswith("\n"):
        text += "\n"
    env.write_text(text + "".join(k + "='" + v + "'\n" for k, v in values.items()))
    env.chmod(0o600)
    cfg = COMPOSE
    # Older offline installations store literal environments in Compose JSON.
    # Only parameterize these four keys; never reserialize a YAML source file.
    try:
        document = json.loads(COMPOSE.read_text())
    except ValueError:
        document = None
    if isinstance(document, dict):
        changed = False
        for service in document["services"].values():
            environment = service.get("environment", {})
            if not isinstance(environment, dict):
                raise ValueError("Unsupported Compose JSON environment")
            for key in values.keys() & environment.keys():
                desired = "${" + key + "}"
                if environment[key] != desired:
                    environment[key] = desired
                    changed = True
        if changed:
            cfg = backup / "candidate.compose.yaml"
            cfg.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
            cfg.chmod(stat.S_IMODE(COMPOSE.stat().st_mode))
    return env, cfg


def changed_services(old, new, values):
    # Prove no image, port, mount, secret or other setting changes.
    old, new = json.loads(json.dumps(old)), json.loads(json.dumps(new))
    names = set()
    for name, service in old["services"].items():
        old_env = service.get("environment", {})
        new_env = new["services"][name].get("environment", {})
        for key in KEYS:
            if key not in old_env:
                continue
            if str(new_env.get(key)).lower() != values[key]:
                raise ValueError("Compose overrides requested value: " + name + "/" + key)
            if str(old_env[key]).lower() != values[key]:
                names.add(name)
            old_env.pop(key)
            new_env.pop(key)
    if old != new or names & PROTECTED:
        raise ValueError("Unexpected Compose configuration changes")
    return names


def running():
    return set(run(*base(), "--profile", "*", "ps", "--status", "running", "--services",
                   capture=True).splitlines())


def inspect_service(name):
    ids = run(*base(), "--profile", "*", "ps", "-q", name, capture=True).splitlines()
    if not ids:
        return []
    return json.loads(run("docker", "inspect", *ids, capture=True))


def start(name):
    run(*base(), "--profile", "*", "up", "-d", "--no-deps", "--no-build",
        "--pull", "never", "--force-recreate", name)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        states = [row["State"] for row in inspect_service(name)]
        if states and all(s["Status"] == "running" and
                          s.get("Health", {}).get("Status", "healthy") == "healthy" for s in states):
            return
        if any(s["Status"] in {"exited", "dead"} or s.get("OOMKilled") or
               s.get("Health", {}).get("Status") == "unhealthy" for s in states):
            break
        time.sleep(2)
    raise RuntimeError("Service is not healthy: " + name)


def replace_file(source, dest):
    fd, filename = tempfile.mkstemp(prefix=".performance-", dir=str(dest.parent))
    os.close(fd)
    try:
        shutil.copy2(str(source), filename)
        os.replace(filename, str(dest))
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def apply(task, values):
    active = running()
    if not {"db", "rabbitmq", "web", "parser"} <= active or "migrate" in active:
        raise ValueError("Expected running MICE installation")
    old = config(base())
    backup = Path(tempfile.mkdtemp(prefix="performance-", dir=str(STATE)))
    for path in (ENV, COMPOSE):
        shutil.copy2(str(path), str(backup / path.name))
    candidate_env, candidate_cfg = candidate(backup, values)
    new = config(base(candidate_env, candidate_cfg))
    affected = changed_services(old, new, values) & active
    for name in sorted(active - PROTECTED):
        desired = new["services"][name].get("environment", {})
        relevant = {key: values[key] for key in KEYS if key in desired}
        if not relevant:
            continue
        rows = inspect_service(name)
        if not rows:
            raise ValueError("Missing running service: " + name)
        image = new["services"][name]["image"]
        if not re.fullmatch(r"mice-[a-z]+:[0-9a-f]{12}", image):
            raise ValueError("Unexpected application image: " + name)
        identity = run("docker", "image", "inspect", "--format", "{{.Id}}", image, capture=True).strip()
        for row in rows:
            if row["Image"] != identity:
                raise ValueError("Running image differs from local tag: " + name)
            env = dict(item.split("=", 1) for item in row["Config"]["Env"] if "=" in item)
            if any(env.get(k, "").lower() != v for k, v in relevant.items()):
                affected.add(name)
    # Keep parser available until all callers have finished; start it first.
    stop_order = sorted(affected, key=lambda n: (n == "parser", n not in {"web", "smtp", "directory-import"}, n))
    start_order = sorted(affected, key=lambda n: (n != "parser", n in {"web", "smtp", "directory-import"}, n))
    marker = STATE / "performance-in-progress"
    (backup / "services.json").write_text(json.dumps(start_order))
    marker.write_text(str(backup) + "\n")
    touched = []
    installed = False
    try:
        for name in stop_order:
            touched.append(name)
            # Celery warm shutdown; avoid cutting off training if a job raced
            # with the idle check. Normal idle shutdown takes seconds.
            run(*base(), "--profile", "*", "stop", "-t",
                "7500" if name in {"training", "neural-training"} else "750", name)
        if any(path.read_bytes() != (backup / path.name).read_bytes() for path in (ENV, COMPOSE)):
            raise ValueError("Installation configuration changed concurrently")
        installed = True
        replace_file(candidate_env, ENV)
        if candidate_cfg != COMPOSE:
            replace_file(candidate_cfg, COMPOSE)
        if config(base()) != new:
            raise ValueError("Published configuration differs from validated configuration")
        for name in start_order:
            start(name)
        # Verify the actual runtime values, not just Compose declarations.
        for name in start_order:
            rows = inspect_service(name)
            for row in rows:
                env = dict(item.split("=", 1) for item in row["Config"]["Env"] if "=" in item)
                if any(env.get(k, "").lower() != values[k] for k in KEYS
                       if k in new["services"][name].get("environment", {})):
                    raise ValueError("Runtime settings differ: " + name)
        marker.unlink()
        return len(affected)
    except Exception:
        # Roll back only our own host configuration; application data untouched.
        try:
            if installed:
                for path in (ENV, COMPOSE):
                    replace_file(backup / path.name, path)
            for name in start_order:
                if name in touched:
                    start(name)
            marker.unlink()
        except Exception as rollback:
            print("Rollback incomplete; restore settings from", backup, file=sys.stderr)
            print(type(rollback).__name__, file=sys.stderr)
        raise


def once():
    if (STATE / "in-progress").exists():
        return
    db("INSERT INTO settings (key,value) VALUES ('performance_host'," +
       literal({"at": time.time()}) + ") ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value;")
    raw = db("SELECT value FROM settings WHERE key='performance_apply';")
    if not raw:
        return
    task = json.loads(raw)
    if task.get("state") not in {"queued", "applying"}:
        return
    if not re.fullmatch(r"[0-9a-f]{32}", task.get("id", "")):
        raise ValueError("Invalid request id")
    values = validate(task["values"])
    if (STATE / "performance-in-progress").exists() or task["state"] == "applying":
        status(task, "failed")
        print("Interrupted performance application. Inspect .mice-update/performance-in-progress.", file=sys.stderr)
        return
    # Never deliberately restart a worker while a persisted job is running.
    if db("SELECT EXISTS(SELECT 1 FROM mice_work_items WHERE status='RUNNING');") == "t":
        return
    claimed = db("UPDATE settings SET value=" +
                 literal({**task, "state": "applying"}) +
                 " WHERE key='performance_apply' AND value->>'state'='queued' AND value->>'id'='" +
                 task["id"] + "' RETURNING value->>'id';")
    if claimed != task["id"]:
        return
    try:
        count = apply(task, values)
    except Exception:
        status(task, "failed")
        raise
    else:
        status(task, "done", count=count)


def main():
    os.umask(0o077)
    os.chdir(str(ROOT))
    if not ENV.is_file() or not COMPOSE.is_file() or any(p.is_symlink() for p in (STATE, ENV, COMPOSE)):
        raise ValueError("Expected regular files in MICE installation")
    STATE.mkdir(mode=0o700, exist_ok=True)
    # Share existing update/deploy locks; the optional timer never competes
    # with a release installation.
    with (STATE / "lock").open("a") as update_lock:
        try:
            fcntl.flock(update_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        build_state = ROOT / ".ml-performance"
        if build_state.is_dir():
            with (build_state / "deploy.lock").open("a") as deploy_lock:
                try:
                    fcntl.flock(deploy_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                once()
        else:
            once()


if __name__ == "__main__":
    main()
