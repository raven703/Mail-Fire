#!/usr/bin/env python3
"""Explicit host-only apply command; no timers, queues or direct DB access."""
import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CORE_KEYS = ("MICE_UNIFIED_ANALYSIS_ENABLED", "MICE_ANALYSIS_CONCURRENCY",
        "MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB",
        "MICE_PARSER_MEMORY", "MICE_PARSER_CPUS", "MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS")
CORE_MEMORY_KEYS = ("MICE_PARSER_MEMORY", "MICE_ANALYSIS_MEMORY")
EXTRA_RESOURCES = {
    "neural": ("MICE_NEURAL_MEMORY", "MICE_NEURAL_CPUS"),
    "ocr-parser": ("MICE_OCR_PARSER_MEMORY", "MICE_OCR_PARSER_CPUS"),
    "ocr-surya": ("MICE_SURYA_MEMORY", "MICE_SURYA_CPUS"),
    "semantic": ("MICE_SEMANTIC_MEMORY", "MICE_SEMANTIC_CPUS"),
    "ml": ("MICE_ML_MEMORY", "MICE_ML_CPUS"),
}
TUNING_LIMITS = {
    "MICE_NEURAL_CONCURRENCY": (1, 4),
    "MICE_NEURAL_THREADS": (0, 32),
    "MICE_NEURAL_INTEROP_THREADS": (0, 32),
    "MICE_OCR_PARSER_CONCURRENCY": (1, 32),
    "MICE_SURYA_CONCURRENCY": (1, 4),
    "MICE_SURYA_GATEWAY_CONCURRENCY": (1, 3),
    "MICE_OCR_QUEUE_SIZE": (0, 16),
    "MICE_OCR_SLOT_WAIT_SECONDS": (0, 30),
}
TUNING_CONSUMERS = {
    "neural": {"MICE_NEURAL_CONCURRENCY", "MICE_NEURAL_THREADS", "MICE_NEURAL_INTEROP_THREADS"},
    "ocr-parser": {"MICE_OCR_PARSER_CONCURRENCY", "MICE_OCR_QUEUE_SIZE", "MICE_OCR_SLOT_WAIT_SECONDS"},
    "ocr-surya": {"MICE_SURYA_CONCURRENCY", "MICE_OCR_QUEUE_SIZE", "MICE_OCR_SLOT_WAIT_SECONDS"},
    "ocr-surya-gateway": {"MICE_SURYA_GATEWAY_CONCURRENCY"},
}
KEYS = CORE_KEYS + tuple(k for pair in EXTRA_RESOURCES.values() for k in pair) + tuple(TUNING_LIMITS)
MEMORY_KEYS = CORE_MEMORY_KEYS + tuple(pair[0] for pair in EXTRA_RESOURCES.values())
CPU_KEYS = ("MICE_PARSER_CPUS", "MICE_ANALYSIS_CPUS") + tuple(pair[1] for pair in EXTRA_RESOURCES.values())
RESOURCE_KEYS = MEMORY_KEYS + CPU_KEYS
MIB = 1024**2
RESOURCE_SERVICES = {"parser": ("MICE_PARSER_MEMORY", "MICE_PARSER_CPUS"),
                     "analysis": ("MICE_ANALYSIS_MEMORY", "MICE_ANALYSIS_CPUS"),
                     **EXTRA_RESOURCES,
                     "neural-training": EXTRA_RESOURCES["neural"]}


def manages_resources(name, values):
    return name in RESOURCE_SERVICES and all(key in values for key in RESOURCE_SERVICES[name])


PROTECTED = {"db", "rabbitmq", "converter", "workspace-cache", "migrate", "frontend"}
# Numerical settings are consumed only by the parser, analysis worker
# command, and the admin UI. Keep the routing switch conservative: old
# installations pass it to many Django processes and queue producers.
NUMERIC_CONSUMERS = {
    "web": set(KEYS[1:]),
    "parser": {"MICE_PARSER_CONCURRENCY", "MICE_SANDBOX_ADDRESS_LIMIT_MIB"},
    "analysis": {"MICE_ANALYSIS_CONCURRENCY"},
    **TUNING_CONSUMERS,
}
LEGACY_SHARED = {
    "publisher", "smtp", "directory-import", "beat", "ingestion", "extraction",
    "ocr", "detection", "ml", "llm", "policy", "notifications", "training",
    "semantic", "neural-training", "neural", "maintenance", "migrate",
}
CANCELLED = False


def uses_setting(name, key):
    if name in PROTECTED:
        return False
    if key == KEYS[0]:
        return True
    if name in NUMERIC_CONSUMERS or name in LEGACY_SHARED:
        return key in NUMERIC_CONSUMERS.get(name, set())
    # Unknown custom services remain conservative rather than guessing.
    return True


def request_cancel(signum, frame):
    global CANCELLED
    CANCELLED = True
    print("Получен сигнал остановки. Завершение текущей операции и восстановление сервисов...",
          file=sys.stderr, flush=True)


def check_cancel():
    if CANCELLED:
        raise InterruptedError("Применение прервано администратором")


def stop_timeout(name):
    if name in {"publisher", "beat"}:
        return 30
    if name in {"web", "smtp", "directory-import"}:
        return 120
    if name in {"training", "neural-training"}:
        return 7500
    # Workers can finish a job that raced the initial idle check.
    return 750
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".mice-update"
ENV = ROOT / ".env"
COMPOSE = ROOT / "compose.yaml"


def run(*args, capture=False, input=None, timeout=None):
    # Shell-exported settings must not override the installation .env.
    env = {k: v for k, v in os.environ.items() if k not in KEYS}
    argv = [str(x) for x in args]
    # Explicit, typed assignments make the source YAML candidate work even
    # if an older Compose uses the project's original .env for interpolation.
    if argv[:2] == ["docker", "compose"] and "--env-file" in argv:
        path = Path(argv[argv.index("--env-file") + 1])
        for line in path.read_text().splitlines():
            match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if match and match[1] in KEYS:
                import shlex
                tokens = shlex.split(match[2], comments=True)
                if len(tokens) == 1 and re.fullmatch(r"[A-Za-z0-9.]+", tokens[0]):
                    env[match[1]] = tokens[0]
    return subprocess.run(argv, check=True, text=True, input=input,
                          env=env, stdout=subprocess.PIPE if capture else None, timeout=timeout,
                          start_new_session=True).stdout


def base(env=None, compose=None, override=None):
    try:
        from .deployment_bundle import workspace_overlay
    except ImportError:
        from deployment_bundle import workspace_overlay
    args = ["docker", "compose", "--ansi", "never", "--project-directory", ROOT,
            "--env-file", env or ENV, "-f", compose or COMPOSE]
    override = override or ROOT / "compose.override.yaml"
    if override.is_file():
        args.extend(("-f", override))
    args.extend(workspace_overlay(ROOT, env or ENV))
    return args


def web_python(code, *, input=None):
    return run(*base(), "exec", "-T", "web", "python", "-c", code,
               input=input, capture=True, timeout=30)


def saved_values():
    raw = web_python("import json; from records.performance_files import read; "
                     "print(json.dumps(read('performance.json')))")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("values"), dict):
        raise ValueError("Сначала сохраните настройки производительности в Web.")
    return data["values"]


def publish_status(values, state, host, count=0):
    # Status is advisory; the settings file remains the source of requested values.
    try:
        web_python("import json,sys; from records.performance_files import write; "
                   "write('status.json', json.load(sys.stdin))",
                   input=json.dumps({"values": values, "state": state, "host": host,
                                     "count": count, "at": time.time()}))
    except Exception:
        print("Не удалось обновить снимок ресурсов в Web.", file=sys.stderr)


def jobs_running(unified=True):
    # Normal application query, not a host-side SQL connection.
    output = web_python("import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','mice.settings'); "
                        "import django; django.setup(); from pipeline.models import WorkItem; "
                        "print('busy' if (WorkItem.objects.filter(status='RUNNING').exists()"
                        + (" or WorkItem.objects.filter(kind='analysis.analyze', status='PENDING').exists()"
                           if not unified else "") + ") else 'idle')")
    result = output.strip().splitlines()[-1]
    if result not in {"busy", "idle"}:
        raise ValueError("Не удалось проверить активные задания")
    return result == "busy"


def validate(values, host=None):
    if not isinstance(values, dict) or not set(CORE_KEYS) <= set(values) <= set(KEYS):
        raise ValueError("Invalid performance request keys; save settings again after upgrading")
    for pair in EXTRA_RESOURCES.values():
        if len(set(pair) & values.keys()) == 1:
            raise ValueError("Both memory and CPU must be specified: " + pair[0])
    for key, (minimum, maximum) in TUNING_LIMITS.items():
        if key in values and (type(values[key]) is not int or not minimum <= values[key] <= maximum):
            raise ValueError("Invalid tuning value: " + key)
    flag, analysis, parser, memory = (values[k] for k in CORE_KEYS[:4])
    if type(flag) is not bool or any(type(v) is not int for v in (analysis, parser, memory)):
        raise ValueError("Invalid performance request types")
    if not (1 <= analysis <= 32 and 1 <= parser <= 32 and 512 <= memory <= 8192):
        raise ValueError("Invalid performance request limits")
    for key in MEMORY_KEYS:
        if key not in values:
            continue
        minimum = 2048 if key == "MICE_PARSER_MEMORY" else 512
        if type(values[key]) is not int or not minimum <= values[key] <= 262144:
            raise ValueError("Invalid memory budget")
    for key in CPU_KEYS:
        if key not in values:
            continue
        value = values[key]
        if type(value) not in (int, float) or not 0.25 <= value <= 64 or round(value, 2) != value:
            raise ValueError("Invalid CPU quota")
    if flag and (analysis > parser or parser * memory + 1024 > values["MICE_PARSER_MEMORY"]):
        raise ValueError("Unsafe unified analysis settings: insufficient parser budget")
    if host is not None:
        if sum(values[k] for k in CORE_MEMORY_KEYS) > host["memory_mib"] - 2048:
            raise ValueError("Insufficient Docker host memory reserve")
        if any(values[k] > host["memory_mib"] for k in MEMORY_KEYS if k in values):
            raise ValueError("Memory limit exceeds Docker host memory")
        if any(values[k] > host["cpus"] for k in CPU_KEYS if k in values):
            raise ValueError("CPU quota exceeds Docker host CPU count")
    return {k: str(values[k]).lower() + ("m" if k in MEMORY_KEYS else "") for k in KEYS if k in values}


def host_resources():
    # Docker's host can be a VM; do not report the shell's physical host RAM.
    info = json.loads(run("docker", "info", "--format", "{{json .}}", capture=True, timeout=30))
    memory, cpus = int(info["MemTotal"]) // MIB, int(info["NCPU"])
    if memory <= 0 or cpus <= 0:
        raise ValueError("Docker host resources unavailable")
    actual = {}
    for name in sorted(set(RESOURCE_SERVICES) & running()):
        rows = inspect_service(name)
        if len(rows) == 1 and rows[0]["State"]["Running"]:
            cfg = rows[0]["HostConfig"]
            nano = cfg.get("NanoCpus", 0)
            quota, period = cfg.get("CpuQuota", 0), cfg.get("CpuPeriod", 0)
            actual[name] = {"memory_mib": cfg["Memory"] // MIB if cfg["Memory"] else "без лимита",
                            "cpus": nano / 10**9 if nano else quota / period if quota > 0 and period > 0 else "без лимита",
                            "pids_limit": cfg["PidsLimit"] if (cfg.get("PidsLimit") or 0) > 0 else "без лимита"}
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
    if not manages_resources(name, values):
        return True
    memory, cpus = expected_resources(name, values)
    cfg = row["HostConfig"]
    nano = cfg.get("NanoCpus", 0)
    quota, period = cfg.get("CpuQuota", 0), cfg.get("CpuPeriod", 0)
    actual_cpu = nano / 10**9 if nano else quota / period if quota > 0 and period > 0 else 0
    return cfg["Memory"] == memory and abs(actual_cpu - cpus) < 0.00001

def config(args):
    return json.loads(run(*args, "--profile", "*", "config", "--format", "json", capture=True))


def read_compose_document():
    """Read portable JSON or YAML without resolving Compose interpolation."""
    raw = COMPOSE.read_text()
    try:
        document = json.loads(raw)
    except ValueError:
        print("Compose YAML: чтение конфигурации...", flush=True)
        try:
            import yaml
        except ImportError:
            # Offline hosts need no additional packages: the running web
            # container can parse YAML without changing any service.
            document = json.loads(web_python(
                "import json, sys, yaml; "
                "print(json.dumps(yaml.safe_load(sys.stdin.read())))",
                input=raw,
            ))
        else:
            try:
                document = yaml.safe_load(raw)
            except yaml.YAMLError as exc:
                raise ValueError("Invalid Compose YAML document") from exc
        # Expand aliases into independent mappings before changing a service.
        # Fail before touching live files if the YAML cannot be represented.
        try:
            document = json.loads(json.dumps(document))
        except (TypeError, ValueError) as exc:
            raise ValueError("Unsupported Compose YAML document") from exc
    if not isinstance(document, dict) or not isinstance(document.get("services"), dict):
        raise ValueError("Invalid Compose document: expected services mapping")
    return document


def candidate_matches(key, actual, desired):
    # Source checkouts use .env interpolation; preserve these expressions,
    # anchors and comments by leaving the original YAML intact if possible.
    if isinstance(actual, str) and re.fullmatch(
            r"\$\{" + re.escape(key) + r"(?::?[-?][^{}]*)?\}", actual):
        return True
    return same_value(key, actual, desired)


def candidate(backup, values):
    env = backup / "candidate.env"
    lines = ENV.read_bytes().decode().splitlines(keepends=True)
    pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
    assignment = re.compile(r'''([ \t]*(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*[ \t]*=[ \t]*)(?:'[^']*'|"(?:\\.|[^"\\])*"|[^\s]*?)([ \t]+\#.*|[ \t]*)''')
    seen = set()
    updated = []
    for line in lines:
        match = pattern.match(line)
        if match and match[1] in values:
            body = line.rstrip("\r\n")
            parts = assignment.fullmatch(body)
            if not parts:
                raise ValueError("Unsupported performance assignment: " + match[1])
            updated.append(parts[1] + values[match[1]] + parts[2] + line[len(body):])
            seen.add(match[1])
        else:
            updated.append(line)
    text = "".join(updated)
    if text and not text.endswith("\n"):
        text += "\n"
    env.write_bytes((text + "".join(k + "=" + v + "\n" for k, v in values.items() if k not in seen)).encode())
    env.chmod(0o600)
    cfg = COMPOSE
    # Portable installations can contain literal settings in JSON or YAML.
    # Synchronize only the allowlisted fields; retain variable expressions.
    # The effective-config proof in apply() guards every unrelated field.
    document = read_compose_document()
    if isinstance(document, dict):
        changed = False
        for name, service in document["services"].items():
            required = (set(RESOURCE_KEYS) | set(TUNING_LIMITS)) if name == "web" else TUNING_CONSUMERS.get(name, set())
            environment = service.setdefault("environment", {}) if name == "web" or required & values.keys() else service.get("environment", {})
            if not isinstance(environment, dict):
                raise ValueError("Unsupported Compose environment mapping")
            for key in sorted(required & values.keys()):
                if key not in environment:
                    environment[key] = values[key]
                    changed = True
            if manages_resources(name, values):
                for field, key in zip(("mem_limit", "cpus"), RESOURCE_SERVICES[name]):
                    desired = values[key]
                    if not candidate_matches(key, service.get(field), desired):
                        service[field] = desired
                        changed = True
                # Some Compose versions normalize service limits into deploy.
                limits = service.get("deploy", {}).get("resources", {}).get("limits", {})
                for field, key in zip(("memory", "cpus"), RESOURCE_SERVICES[name]):
                    if field in limits:
                        desired = values[key]
                        if not candidate_matches(key, limits[field], desired):
                            limits[field] = desired
                            changed = True
            for key in values.keys() & environment.keys():
                desired = values[key]
                if not candidate_matches(key, environment[key], desired):
                    environment[key] = desired
                    changed = True
        if changed:
            cfg = backup / "candidate.compose.yaml"
            cfg.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
            cfg.chmod(stat.S_IMODE(COMPOSE.stat().st_mode))
    return env, cfg


LEGACY_OVERRIDE = "# MICE generated performance override v2\n"


def candidate_override(backup, values):
    path = ROOT / "compose.override.yaml"
    if not path.exists():
        return path
    if path.is_symlink() or not path.is_file():
        raise ValueError("Unsafe Compose override")
    raw = path.read_text()
    if not raw.startswith(LEGACY_OVERRIDE):
        return path  # Never rewrite user-owned override.
    doc = json.loads(raw[len(LEGACY_OVERRIDE):])
    if set(doc) != {"services"} or not isinstance(doc["services"], dict):
        raise ValueError("Legacy performance override contains unrelated fields")
    for name, spec in doc["services"].items():
        if not isinstance(spec, dict) or set(spec) - {"environment", "mem_limit", "cpus", "deploy"}:
            raise ValueError("Legacy performance override contains unrelated fields")
        env = spec.get("environment", {})
        if not isinstance(env, dict) or set(env) - set(KEYS):
            raise ValueError("Legacy performance override contains unrelated environment")
        if set(spec) & {"mem_limit", "cpus", "deploy"} and name not in RESOURCE_SERVICES:
            raise ValueError("Legacy performance override contains unrelated limits")
        for key in env:
            if key in values:
                env[key] = values[key]
        if manages_resources(name, values):
            memory, cpu = RESOURCE_SERVICES[name]
            if "mem_limit" in spec:
                spec["mem_limit"] = values[memory]
            if "cpus" in spec:
                spec["cpus"] = float(values[cpu])
            if "deploy" in spec:
                deploy = spec["deploy"]
                if set(deploy) != {"resources"} or set(deploy["resources"]) != {"limits"}:
                    raise ValueError("Legacy performance override contains unrelated deploy fields")
                limits = deploy["resources"]["limits"]
                if set(limits) - {"memory", "cpus"}:
                    raise ValueError("Legacy performance override contains unrelated limits")
                if "memory" in limits:
                    limits["memory"] = values[memory]
                if "cpus" in limits:
                    limits["cpus"] = float(values[cpu])
    target = backup / "candidate.override.yaml"
    target.write_text(LEGACY_OVERRIDE + json.dumps(doc, indent=2) + "\n")
    target.chmod(0o600)
    return target


def same_value(key, actual, desired):
    try:
        if key in MEMORY_KEYS:
            return limit_bytes(actual) == limit_bytes(desired)
        if key in CPU_KEYS:
            return float(actual) == float(desired)
        return str(actual).lower() == str(desired).lower()
    except (ValueError, TypeError):
        return False


def changed_services(old, new, values):
    # Prove no image, port, mount, secret or unrelated setting changes.
    old, new = json.loads(json.dumps(old)), json.loads(json.dumps(new))
    names = set()
    for name, service in old["services"].items():
        target = new["services"][name]
        old_env = service.get("environment", {})
        new_env = target.get("environment", {})
        required = (set(RESOURCE_KEYS) | set(TUNING_LIMITS)) if name == "web" else TUNING_CONSUMERS.get(name, set())
        if not (required & values.keys()) <= set(new_env):
            raise ValueError("Missing resource/tuning environment: " + name)
        for key in values:
            added = key in required and key in new_env
            if key not in old_env and not added:
                continue
            if not same_value(key, new_env.get(key), values[key]):
                raise ValueError("Compose overrides requested value: " + name + "/" + key
                                 + " (expected " + values[key] + ", got "
                                 + str(new_env.get(key)) + "). Check custom override or update source Compose.")
            if not same_value(key, old_env.get(key), values[key]):
                if name in PROTECTED and name != "migrate":
                    raise ValueError("Unexpected performance setting change on protected service: " + name)
                if uses_setting(name, key):
                    names.add(name)
            old_env.pop(key, None)
            new_env.pop(key)
        # Portable gateway declarations may lack an environment mapping.
        # Ignore only an empty mapping after removing approved fields.
        if not old_env and not new_env:
            service.pop("environment", None)
            target.pop("environment", None)
        if manages_resources(name, values):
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
        "--force-recreate", name, timeout=300)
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


def apply(values):
    active = running()
    if not {"db", "rabbitmq", "web", "parser"} <= active or "migrate" in active:
        raise ValueError("Expected running MICE installation")
    old = config(base())
    backup = Path(tempfile.mkdtemp(prefix="performance-", dir=str(STATE)))
    override = ROOT / "compose.override.yaml"
    paths = (ENV, COMPOSE, override) if override.exists() else (ENV, COMPOSE)
    if any(path.is_symlink() for path in paths):
        raise ValueError("Unsafe configuration path")
    for path in paths:
        shutil.copy2(str(path), str(backup / path.name))
    candidate_env, candidate_cfg = candidate(backup, values)
    new_override = candidate_override(backup, values)
    new = config(base(candidate_env, candidate_cfg, new_override))
    affected = changed_services(old, new, values) & active
    for name in sorted(active - PROTECTED):
        desired = new["services"][name].get("environment", {})
        relevant = {key: values[key] for key in values if key in desired and uses_setting(name, key)}
        if not relevant and not manages_resources(name, values):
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
            if (any(not same_value(k, env.get(k), v) for k, v in relevant.items())
                    or not actual_matches(name, row, values)):
                affected.add(name)
    # Keep parser available until all callers have finished; start it first.
    stop_order = sorted(affected, key=lambda n: (n == "parser", n not in {"web", "smtp", "directory-import"}, n))
    start_order = sorted(affected, key=lambda n: (n != "parser", n in {"web", "smtp", "directory-import"}, n))
    print("Будут пересозданы: " + (", ".join(start_order) or "нет сервисов"), flush=True)
    check_cancel()
    # Offline Compose versions lack --pull. Require explicit never policy
    # and already verified local images before any service is stopped.
    for name in affected:
        if new["services"][name].get("pull_policy") != "never":
            raise ValueError("Offline pull_policy must be never: " + name)
    if not affected and ENV.read_bytes() == candidate_env.read_bytes() and candidate_cfg == COMPOSE and new_override == override:
        return 0
    marker = STATE / "performance-in-progress"
    (backup / "services.json").write_text(json.dumps(start_order))
    marker.write_text(str(backup) + "\n")
    touched = []
    installed = False
    try:
        for name in stop_order:
            check_cancel()
            touched.append(name)
            seconds = stop_timeout(name)
            print("Остановка " + name + " (тайм-аут " + str(seconds) + " с)", flush=True)
            run(*base(), "--profile", "*", "stop", "-t", str(seconds), name,
                timeout=seconds + 60)
            check_cancel()
        if any(path.read_bytes() != (backup / path.name).read_bytes() for path in paths) or (override.exists() != (override in paths)):
            raise ValueError("Installation configuration changed concurrently")
        check_cancel()
        installed = True
        replace_file(candidate_env, ENV)
        if candidate_cfg != COMPOSE:
            replace_file(candidate_cfg, COMPOSE)
        if new_override != override:
            replace_file(new_override, override)
        if config(base()) != new:
            raise ValueError("Published configuration differs from validated configuration")
        for name in start_order:
            check_cancel()
            start(name)
        check_cancel()
        # Verify the actual runtime values, not just Compose declarations.
        for name in start_order:
            rows = inspect_service(name)
            for row in rows:
                env = dict(item.split("=", 1) for item in row["Config"]["Env"] if "=" in item)
                if (any(not same_value(k, env.get(k), values[k]) for k in values
                       if k in new["services"][name].get("environment", {}) and uses_setting(name, k))
                        or not actual_matches(name, row, values)):
                    raise ValueError("Runtime settings differ: " + name)
        check_cancel()
        marker.unlink()
        return len(affected)
    except (Exception, KeyboardInterrupt):
        # Roll back only our own host configuration; application data untouched.
        try:
            if installed:
                for path in paths:
                    replace_file(backup / path.name, path)
            failures = []
            for name in start_order:
                if name in touched:
                    try:
                        start(name)
                    except (Exception, KeyboardInterrupt) as rollback:
                        failures.append(name)
                        print("Не удалось восстановить сервис: " + name, file=sys.stderr)
            if failures:
                raise RuntimeError("Services not restored: " + ", ".join(failures))
            marker.unlink()
        except (Exception, KeyboardInterrupt) as rollback:
            print("Rollback incomplete; restore settings from", backup, file=sys.stderr)
            print(type(rollback).__name__, file=sys.stderr)
        raise


def once():
    if (STATE / "in-progress").exists() or (STATE / "performance-in-progress").exists():
        raise ValueError("Обнаружена незавершённая операция обновления; проверьте резервные копии.")
    desired = saved_values()
    host = host_resources()
    try:
        values = validate(desired, host)
        if jobs_running(desired[KEYS[0]]):
            raise ValueError("Есть активные задания или ожидающие задания единого анализа. Дождитесь завершения и повторите команду.")
        count = apply(values)
    except Exception:
        publish_status(desired, "failed", host)
        raise
    else:
        try:
            host = host_resources()
        except Exception:
            host = {}
        publish_status(desired, "done", host, count)
        print("Настройки применены. Пересоздано сервисов:", count)


def main():
    # Old timer installations may still invoke this path. Do not silently
    # apply settings from a timer; only the explicit wrapper enables changes.
    if sys.argv[1:] != ["--apply"]:
        print("Для применения настроек запустите ./apply-performance.sh")
        return
    global CANCELLED
    CANCELLED = False
    signal.signal(signal.SIGINT, request_cancel)
    signal.signal(signal.SIGTERM, request_cancel)
    os.umask(0o077)
    os.chdir(str(ROOT))
    if not ENV.is_file() or not COMPOSE.is_file() or any(p.is_symlink() for p in (STATE, ENV, COMPOSE)):
        raise ValueError("Expected regular files in MICE installation")
    STATE.mkdir(mode=0o700, exist_ok=True)
    # Share existing update/deploy locks.
    with (STATE / "lock").open("a") as update_lock:
        try:
            fcntl.flock(update_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Другая операция обновления уже выполняется")
        build_state = ROOT / ".ml-performance"
        if build_state.is_dir():
            with (build_state / "deploy.lock").open("a") as deploy_lock:
                try:
                    fcntl.flock(deploy_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError("Другая операция развёртывания уже выполняется")
                once()
        else:
            once()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Ошибка применения:", exc, file=sys.stderr)
        sys.exit(1)
