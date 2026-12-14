#!/usr/bin/env python3
"""Optional host-only one-shot applier; no Docker socket in any container."""
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KEYS = ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB",
        "MICE_PARSER_MEMORY", "MICE_PARSER_CPUS", "MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")
MEMORY_KEYS = ("MICE_PARSER_MEMORY", "MICE_ANALYSIS_MEMORY")
CPU_KEYS = ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS")
RESOURCE_KEYS = MEMORY_KEYS + CPU_KEYS
MIB = 1024**2
RESOURCE_SERVICES = {"parser": ("MICE_PARSER_MEMORY", "MICE_PARSER_CPUS"),
                     "analysis": ("MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")}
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
    value = {"id": task["id"], "state": state, "mode": task.get("mode", "apply"),
             "values": task["values"], **extra}
    db("UPDATE settings SET value=" + literal(value) +
       " WHERE key='performance_apply' AND value->>'id'='" + task["id"] + "';")


def validate(values, host=None):
    if not isinstance(values, dict) or set(values) != set(KEYS):
        raise ValueError("Invalid performance request keys; save settings again after upgrading")
    flag, analysis, parser, memory = (values[k] for k in KEYS[:4])
    if type(flag) is not bool or any(type(v) is not int for v in (analysis, parser, memory)):
        raise ValueError("Invalid performance request types")
    if not (1 <= analysis <= 32 and 1 <= parser <= 32 and 512 <= memory <= 8192):
        raise ValueError("Invalid performance request limits")
    for key, minimum in zip(MEMORY_KEYS, (2048, 512)):
        if type(values[key]) is not int or not minimum <= values[key] <= 262144:
            raise ValueError("Invalid memory budget")
    for key in CPU_KEYS:
        value = values[key]
        if type(value) not in (int, float) or not 0.25 <= value <= 64 or round(value, 2) != value:
            raise ValueError("Invalid CPU quota")
    if flag and (analysis > parser or parser * memory + 1024 > values["MICE_PARSER_MEMORY"]):
        raise ValueError("Unsafe unified analysis settings: insufficient parser budget")
    if host is not None:
        if sum(values[k] for k in MEMORY_KEYS) > host["memory_mib"] - 2048:
            raise ValueError("Insufficient Docker host memory reserve")
        if any(values[k] > host["cpus"] for k in CPU_KEYS):
            raise ValueError("CPU quota exceeds Docker host CPU count")
    return {k: str(values[k]).lower() + ("m" if k in MEMORY_KEYS else "") for k in KEYS}


def host_resources():
    # Docker's host can be a VM; do not report the shell's physical host RAM.
    info = json.loads(run("docker", "info", "--format", "{{json .}}", capture=True, timeout=30))
    memory, cpus = int(info["MemTotal"]) // MIB, int(info["NCPU"])
    if memory <= 0 or cpus <= 0:
        raise ValueError("Docker host resources unavailable")
    actual = {}
    for name in RESOURCE_SERVICES:
        rows = inspect_service(name)
        if len(rows) == 1 and rows[0]["State"]["Running"]:
            cfg = rows[0]["HostConfig"]
            nano = cfg.get("NanoCpus", 0)
            quota, period = cfg.get("CpuQuota", 0), cfg.get("CpuPeriod", 0)
            actual[name] = {"memory_mib": cfg["Memory"] // MIB if cfg["Memory"] else "без лимита",
                            "cpus": nano / 10**9 if nano else quota / period if quota > 0 and period > 0 else "без лимита",
                            "pids_limit": cfg.get("PidsLimit") or "без лимита"}
    return {"at": time.time(), "memory_mib": memory, "cpus": cpus, "actual": actual}


def limit_bytes(value):
    match = re.fullmatch(r"([0-9]+)([kmg]?(?:i?b)?)", str(value).strip().lower())
    if not match:
        raise ValueError("Invalid Compose memory limit")
    return int(match[1]) * {"k": 1024, "m": MIB, "g": 1024*MIB}.get(match[2][:1], 1)


def expected_resources(name, values):
    memory, cpu = RESOURCE_SERVICES[name]
    return limit_bytes(values[memory]), float(values[cpu])


def actual_matches(name, row, values):
    if name not in RESOURCE_SERVICES:
        return True
    memory, cpus = expected_resources(name, values)
    cfg = row["HostConfig"]
    nano = cfg.get("NanoCpus", 0)
    quota, period = cfg.get("CpuQuota", 0), cfg.get("CpuPeriod", 0)
    actual_cpu = nano / 10**9 if nano else quota / period if quota > 0 and period > 0 else 0
    return cfg["Memory"] == memory and abs(actual_cpu - cpus) < 0.00001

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
    # Only parameterize allowlisted settings; never reserialize a YAML source file.
    try:
        document = json.loads(COMPOSE.read_text())
    except ValueError:
        document = None
    if isinstance(document, dict):
        changed = False
        for name, service in document["services"].items():
            environment = service.setdefault("environment", {}) if name == "web" else service.get("environment", {})
            if not isinstance(environment, dict):
                raise ValueError("Unsupported Compose JSON environment")
            if name == "web":
                for key in RESOURCE_KEYS:
                    if key not in environment:
                        environment[key] = "${" + key + "}"
                        changed = True
            if name in RESOURCE_SERVICES:
                for field, key in zip(("mem_limit", "cpus"), RESOURCE_SERVICES[name]):
                    desired = "${" + key + "}"
                    if service.get(field) != desired:
                        service[field] = desired
                        changed = True
                # Some Compose versions normalize service limits into deploy.
                limits = service.get("deploy", {}).get("resources", {}).get("limits", {})
                for field, key in zip(("memory", "cpus"), RESOURCE_SERVICES[name]):
                    if field in limits:
                        desired = "${" + key + "}"
                        if limits[field] != desired:
                            limits[field] = desired
                            changed = True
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
    # Prove no image, port, mount, secret or unrelated setting changes.
    old, new = json.loads(json.dumps(old)), json.loads(json.dumps(new))
    names = set()
    for name, service in old["services"].items():
        target = new["services"][name]
        old_env = service.get("environment", {})
        new_env = target.get("environment", {})
        if name == "web" and not set(RESOURCE_KEYS) <= set(new_env):
            raise ValueError("Missing web resource environment; update Compose")
        for key in KEYS:
            added = name == "web" and key in RESOURCE_KEYS and key in new_env
            if key not in old_env and not added:
                continue
            if str(new_env.get(key)).lower() != values[key]:
                raise ValueError("Compose overrides requested value: " + name + "/" + key)
            if str(old_env.get(key)).lower() != values[key] and name != "migrate":
                names.add(name)
            old_env.pop(key, None)
            new_env.pop(key)
        if name in RESOURCE_SERVICES:
            mem, cpu = expected_resources(name, values)
            if limit_bytes(target.get("mem_limit")) != mem or float(target.get("cpus", 0)) != cpu:
                raise ValueError("Compose resource override or outdated YAML: " + name)
            for field in ("mem_limit", "cpus"):
                if service.get(field) != target.get(field):
                    names.add(name)
                service.pop(field, None)
                target.pop(field, None)
            old_limits = service.get("deploy", {}).get("resources", {}).get("limits", {})
            new_limits = target.get("deploy", {}).get("resources", {}).get("limits", {})
            for field, expected, convert in (("memory", mem, limit_bytes), ("cpus", cpu, float)):
                if field in new_limits:
                    if convert(new_limits[field]) != expected:
                        raise ValueError("Unexpected deploy limit: " + name)
                    if old_limits.get(field) != new_limits[field]:
                        names.add(name)
                    new_limits.pop(field)
                    old_limits.pop(field, None)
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


def apply(task, values, *, stage_only=False):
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
        if not relevant and name not in RESOURCE_SERVICES:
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
            if (any(env.get(k, "").lower() != v for k, v in relevant.items())
                    or not actual_matches(name, row, values)):
                affected.add(name)
    # Keep parser available until all callers have finished; start it first.
    stop_order = sorted(affected, key=lambda n: (n == "parser", n not in {"web", "smtp", "directory-import"}, n))
    start_order = sorted(affected, key=lambda n: (n != "parser", n in {"web", "smtp", "directory-import"}, n))
    if stage_only:
        # Only write validated configuration, never stop/start a service.
        # JSON compatibility may require changing the portable Compose fields.
        if any(path.read_bytes() != (backup / path.name).read_bytes() for path in (ENV, COMPOSE)):
            raise ValueError("Installation configuration changed concurrently")
        try:
            replace_file(candidate_env, ENV)
            if candidate_cfg != COMPOSE:
                replace_file(candidate_cfg, COMPOSE)
            if config(base()) != new:
                raise ValueError("Published configuration differs from validated configuration")
        except Exception:
            for path in (ENV, COMPOSE):
                replace_file(backup / path.name, path)
            raise
        command = shlex.join(str(arg) for arg in (
            *base(), "--profile", "*", "up", "-d", "--no-deps", "--no-build",
            "--pull", "never", "--force-recreate", *start_order)) if start_order else ""
        print("Настройки записаны. Контейнеры не перезапускались.")
        if command:
            print("После завершения текущих заданий: " + command)
        return {"count": len(affected), "command": command}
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
                if (any(env.get(k, "").lower() != values[k] for k in KEYS
                       if k in new["services"][name].get("environment", {}))
                        or not actual_matches(name, row, values)):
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
    host = host_resources()
    db("INSERT INTO settings (key,value) VALUES ('performance_host'," +
       literal(host) + ") ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value;")
    raw = db("SELECT value FROM settings WHERE key='performance_apply';")
    if not raw:
        return
    task = json.loads(raw)
    if task.get("state") not in {"queued", "applying"}:
        return
    if not re.fullmatch(r"[0-9a-f]{32}", task.get("id", "")):
        raise ValueError("Invalid request id")
    mode = task.get("mode", "apply")
    try:
        if mode not in {"stage", "apply"}:
            raise ValueError("Invalid request mode")
        values = validate(task["values"], host)
    except ValueError as exc:
        status(task, "failed", error=str(exc))
        raise
    if (STATE / "performance-in-progress").exists() or task["state"] == "applying":
        status(task, "failed")
        print("Interrupted performance application. Inspect .mice-update/performance-in-progress.", file=sys.stderr)
        return
    # Never deliberately restart a worker while a persisted job is running.
    if mode == "apply" and db("SELECT EXISTS(SELECT 1 FROM mice_work_items WHERE status='RUNNING');") == "t":
        return
    claimed = db("UPDATE settings SET value=" +
                 literal({**task, "state": "applying"}) +
                 " WHERE key='performance_apply' AND value->>'state'='queued' AND value->>'id'='" +
                 task["id"] + "' RETURNING value->>'id';")
    if claimed != task["id"]:
        return
    try:
        result = apply(task, values, stage_only=mode == "stage")
    except Exception:
        status(task, "failed")
        raise
    else:
        if mode == "stage":
            status(task, "staged", **result)
        else:
            status(task, "done", count=result)
            # Refresh real cgroup limits after successful automatic application.
            try:
                db("UPDATE settings SET value=" + literal(host_resources()) + " WHERE key='performance_host';")
            except Exception:
                print("Resource telemetry refresh failed", file=sys.stderr)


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
