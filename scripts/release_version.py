"""Calendar release manifests and verified installation records (Python 3.7+)."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

COMPONENTS = ("runtime", "nginx", "parser", "ocr", "surya", "semantic", "neural", "training")
RECORD = "/mice-metrics/installed-release.json"
PENDING = "/mice-metrics/pending-release.json"
REVISION = re.compile(r"[0-9a-f]{40,64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def version_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[1-9][0-9]*", value):
        raise ValueError("Invalid calendar release version")
    y, m, d, n = map(int, value.split("."))
    date(y, m, d)
    return y, m, d, n


def validate(record):
    version_key(record["release"])
    if not REVISION.fullmatch(record["revision"]):
        raise ValueError("Invalid release Git revision")
    rows = record["images"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Empty release image manifest")
    seen = set()
    for row in rows:
        component = row["component"]
        if component not in COMPONENTS or component in seen:
            raise ValueError("Unknown or duplicate release component")
        seen.add(component)
        if not re.fullmatch("mice-" + component + ":[0-9a-f]{12}", row["tag"]):
            raise ValueError("Invalid release image tag")
        if not IMAGE_ID.fullmatch(row["id"]):
            raise ValueError("Invalid release image ID")
    return record


def require_complete(record):
    validate(record)
    if {r["component"] for r in record["images"]} != set(COMPONENTS):
        raise ValueError("A complete release requires all eight application images; run ./build.sh")
    return record


def read(path):
    return validate(json.loads(Path(path).read_text()))


def capture(*args):
    return subprocess.check_output([str(a) for a in args], text=True).strip()


def build_record(path, revision, version, rows):
    record = validate({"release": version.strip(), "revision": revision.strip(),
                       "images": [{k: row[k] for k in ("component", "tag", "id")} for row in rows
                                  if row["component"] in COMPONENTS]})
    atomic_json(path, record)
    return record


def atomic_json(path, record):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", dir=str(path.parent), delete=False) as f:
        name = f.name
        try:
            json.dump(record, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.chmod(name, 0o600)
            os.replace(name, str(path))
        finally:
            if os.path.exists(name):
                os.unlink(name)


def check_upgrade(previous, candidate):
    require_complete(candidate)
    if previous is None:
        return
    require_complete(previous)
    if version_key(candidate["release"]) < version_key(previous["release"]):
        raise ValueError("Release downgrade is forbidden")
    if candidate["release"] == previous["release"] and candidate["revision"] != previous["revision"]:
        raise ValueError("Different Git revision uses the installed release number; increase VERSION")


def compose_config(base, all_profiles=False):
    return json.loads(capture(*base, *(["--profile", "*"] if all_profiles else []),
                              "config", "--format", "json"))


def component_for(tag):
    match = re.fullmatch(r"mice-([a-z]+):[0-9a-f]{12}", tag)
    return match[1] if match and match[1] in COMPONENTS else None


def verify_config(record, config):
    require_complete(record)
    expected = {r["component"]: r for r in record["images"]}
    required = {"web": "runtime", "migrate": "runtime", "frontend": "nginx"}
    for name, component in required.items():
        if config["services"].get(name, {}).get("image") != expected[component]["tag"]:
            raise ValueError("Service " + name + " does not match the release image tag")
    for name, spec in config["services"].items():
        tag = spec["image"]
        component = component_for(tag)
        if (component and expected[component]["tag"] != tag) or (not component and any(
                tag.startswith("mice-" + c + ":") for c in COMPONENTS)):
            raise ValueError("Service " + name + " does not match the release image tag")
    for row in expected.values():
        actual = capture("docker", "image", "inspect", row["tag"], "--format", "{{.Id}}")
        if actual != row["id"]:
            raise ValueError("Release image ID mismatch: " + row["tag"])


def inspect_services(base, record, config):
    """Snapshot exact Docker IDs, without giving web access to the Docker socket."""
    expected = {r["component"]: r for r in record["images"]}
    services = []
    for name, spec in sorted(config["services"].items()):
        component = component_for(spec["image"])
        if not component:
            continue
        row = expected[component]
        ids = capture(*base, "ps", "-a", "-q", name).splitlines()
        containers = json.loads(capture("docker", "inspect", *ids)) if ids else []
        containers = [c for c in containers if
                      (c["Config"].get("Labels") or {}).get("com.docker.compose.oneoff", "").lower() != "true"]
        active = [c for c in containers if c["State"]["Running"] or name == "migrate"]
        actual = sorted({c["Image"] for c in active})
        good = bool(active) and actual == [row["id"]] and all(
            (c["State"]["Status"] == "exited" and c["State"]["ExitCode"] == 0) if name == "migrate"
            else c["State"]["Running"] and c["State"].get("Health", {}).get("Status", "healthy") == "healthy"
            for c in active)
        services.append({"service": name, "component": component, "tag": row["tag"],
                         "expected_id": row["id"], "actual_ids": actual,
                         "status": "match" if good else "mismatch" if active else "not_running"})
    return services


def read_shared(base, path):
    result = subprocess.run([*map(str, base), "exec", "-T", "web", "python", "-c",
                             "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                             "print(p.read_text() if p.exists() else '')", path],
                            stdout=subprocess.PIPE, text=True, check=True)
    return validate(json.loads(result.stdout)) if result.stdout.strip() else None


def installed(base):
    return read_shared(base, RECORD)


def write_shared(base, record, path, clear_pending=False):
    code = ("import os,sys,tempfile; "
            "fd,p=tempfile.mkstemp(prefix='.release-',dir='/mice-metrics'); "
            "f=os.fdopen(fd,'w'); f.write(sys.stdin.read()); f.close(); "
            "os.chmod(p,0o644); os.replace(p,sys.argv[1]); "
            "os.unlink(sys.argv[2]) if len(sys.argv)>2 and os.path.exists(sys.argv[2]) else None")
    config = compose_config(base)
    volume = config["volumes"]["resources"]["name"]
    # Confirm the existing web container actually mounts this named volume.
    ids = capture(*base, "ps", "-q", "web").splitlines()
    if len(ids) != 1:
        raise ValueError("Expected one running web container")
    web = json.loads(capture("docker", "inspect", ids[0]))[0]
    if not any(m["Type"] == "volume" and m["Name"] == volume
               and m["Destination"] == "/mice-metrics" for m in web["Mounts"]):
        raise ValueError("Web metrics volume does not match Compose")
    capture("docker", "volume", "inspect", volume)
    # A short-lived host-side helper writes the record, not the web process.
    # This works even when the hardened web container has no DAC capabilities.
    subprocess.run(["docker", "run", "--rm", "-i", "--pull=never", "--network=none",
                    "--read-only", "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE",
                    "--security-opt", "no-new-privileges:true", "--user", "0",
                    "-v", volume + ":/mice-metrics", "--entrypoint", "python", web["Image"],
                    "-c", code, path, *([PENDING] if clear_pending else [])],
                   input=json.dumps(record, ensure_ascii=False) + "\n", text=True, check=True)


def mark_pending(base, record):
    require_complete(record)
    write_shared(base, record, PENDING)


def publish(base, record):
    verify_config(record, compose_config(base, all_profiles=True))
    services = inspect_services(base, record, compose_config(base))
    mismatches = [s["service"] for s in services if s["status"] != "match"]
    if mismatches:
        raise ValueError("Release not confirmed; services not ready or mismatched: " + ", ".join(mismatches))
    snapshot = dict(record, services=services)
    # A host-side Docker inspection is authoritative only at this instant.
    from datetime import datetime, timezone
    snapshot["verified_at"] = datetime.now(timezone.utc).isoformat()
    write_shared(base, snapshot, RECORD, clear_pending=True)
    print("MICE " + record["release"] + " (" + record["revision"][:12] + ") — проверено")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "check", "pending", "publish", "show"))
    parser.add_argument("manifest", nargs="?")
    args = parser.parse_args()
    base = ["docker", "compose"]
    if args.action == "build":
        revision = capture("git", "rev-parse", "HEAD")
        version = capture("git", "show", "HEAD:VERSION")
        path = Path(args.manifest)
        build_record(path.parent / "release.json", revision, version, json.loads(path.read_text()))
    elif args.action == "show":
        record = installed(base)
        pending = read_shared(base, PENDING)
        if record:
            record = dict(record, current_services=inspect_services(base, record, compose_config(base)))
        print(json.dumps({"installed": record, "pending": pending}, ensure_ascii=False, indent=2))
    else:
        record = require_complete(read(args.manifest))
        if record["revision"] != capture("git", "rev-parse", "HEAD") or record["release"] != capture("git", "show", "HEAD:VERSION"):
            raise ValueError("Release manifest is not for current HEAD")
        if args.action == "check":
            check_upgrade(installed(base), record)
        elif args.action == "pending":
            mark_pending(base, record)
        else:
            publish(base, record)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit("Ошибка версии MICE: " + str(error))
