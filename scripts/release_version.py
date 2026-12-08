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
    for name, spec in config["services"].items():
        tag = spec["image"]
        component = component_for(tag)
        if component and expected[component]["tag"] != tag:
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


def installed(base):
    result = subprocess.run([*map(str, base), "exec", "-T", "web", "python", "-c",
                             "from pathlib import Path; p=Path('/mice-metrics/installed-release.json'); "
                             "print(p.read_text() if p.exists() else '')"],
                            stdout=subprocess.PIPE, text=True, check=True)
    return validate(json.loads(result.stdout)) if result.stdout.strip() else None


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
    code = ("import os,sys,tempfile; "
            "fd,p=tempfile.mkstemp(prefix='.release-',dir='/mice-metrics'); "
            "f=os.fdopen(fd,'w'); f.write(sys.stdin.read()); f.close(); "
            "os.chmod(p,0o644); os.replace(p,'/mice-metrics/installed-release.json')")
    subprocess.run([*map(str, base), "exec", "-T", "--user", "0", "web", "python", "-c", code],
                   input=json.dumps(snapshot, ensure_ascii=False) + "\n", text=True, check=True)
    print("MICE " + record["release"] + " (" + record["revision"][:12] + ") — проверено")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "check", "publish", "show"))
    parser.add_argument("manifest", nargs="?")
    args = parser.parse_args()
    base = ["docker", "compose"]
    if args.action == "build":
        revision = capture("git", "rev-parse", "HEAD")
        version = capture("git", "show", "HEAD:VERSION")
        path = Path(args.manifest)
        build_record(path.parent / "release.json", revision, version, json.loads(path.read_text()))
    elif args.action == "show":
        print(json.dumps(installed(base), ensure_ascii=False, indent=2))
    else:
        record = require_complete(read(args.manifest))
        if args.action == "check":
            check_upgrade(installed(base), record)
        else:
            publish(base, record)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit("Ошибка версии MICE: " + str(error))
