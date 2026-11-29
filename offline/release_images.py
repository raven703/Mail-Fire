"""Create separate release tags from working source and installed LOCAL packages."""
import copy
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from build_bundle import ROOT, query, run, sha
from prepare_clean_context import copy_context


def prepare_release(source, containers, work, semantic_cache):
    context = Path(work) / "release-context"
    context.mkdir()
    copy_context(source, context)
    shutil.copy2(ROOT / "offline/Dockerfile.clean", context / "Dockerfile")
    shutil.copy2(ROOT / ".dockerignore", context / ".dockerignore")
    # Apply the historical snapshot diagnostic without changing working source.
    restoration = context / "policy_engine/restoration.py"
    text = restoration.read_text()
    line = '    snapshot = Path(snapshot or settings.BASE_DIR / SNAPSHOT)\n'
    if line in text:
        text = text.replace(line, line + '    if not snapshot.is_file():\n        raise ValueError("Historical RU2 snapshot is not included; provide --snapshot explicitly")\n', 1)
        restoration.write_text(text)
    source_hash = hashlib.sha256()
    for path in sorted(context.rglob("*")):
        if path.is_file():
            source_hash.update(path.relative_to(context).as_posix().encode())
            source_hash.update(sha(path).encode())
    identity = source_hash.hexdigest()
    base = query(["docker", "image", "inspect", "ghcr.io/astral-sh/uv:python3.12-bookworm-slim"])[0]
    selected = copy.deepcopy(containers)
    records = []
    runtime_services = {"web", "migrate", "publisher", "beat", "ingestion", "analysis", "extraction", "ocr",
                        "detection", "policy", "notifications", "maintenance"}
    reused = {"parser": "mice-parser:latest", "ocr-parser": "mice-ocr:latest",
              "frontend": "mice-web:latest", "converter": "mice-converter:latest"}
    built = {}
    for name, c in selected.items():
        if name == "semantic":
            continue
        if name in runtime_services or name == "neural":
            kind = "neural" if name == "neural" else "runtime"
            if kind not in built:
                donor = query(["docker", "image", "inspect", "mice-" + kind + ":latest"])[0]
                # Both dependency donors and clean base must use the identical Python/base layers.
                if donor["RootFS"]["Layers"][:len(base["RootFS"]["Layers"])] != base["RootFS"]["Layers"]:
                    raise RuntimeError("Dependency donor does not share clean base: " + kind)
                key = hashlib.sha256((identity + base["Id"] + donor["Id"]).encode()).hexdigest()[:20]
                tag = "mice-offline-release/" + kind + ":" + key
                exists = subprocess.run(["docker", "image", "inspect", tag],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                if not exists:
                    print("Creating separate clean release image " + tag + " (local dependencies only)", flush=True)
                    with (Path(work) / (kind + "-build.log")).open("wb") as log:
                        run(["docker", "build", "--pull=false", "--network=none", "--build-arg", "BASE_IMAGE=" + base["Id"],
                             "--build-arg", "DEPENDENCY_IMAGE=" + donor["Id"], "-t", tag, str(context)],
                            stdout=log, env={**os.environ, "DOCKER_BUILDKIT": "0"})
                built[kind] = (query(["docker", "image", "inspect", tag])[0], tag)
            image, tag = built[kind]
            reason = "Clean working-source release; installed " + kind + " dependencies reused without downloads"
        else:
            original = reused.get(name, c["Image"])
            image = query(["docker", "image", "inspect", original])[0]
            tag = "mice-offline-release/" + name + ":" + image["Id"].split(":")[1][:20]
            run(["docker", "tag", image["Id"], tag])
            reason = "Explicit local release selection; no historical image restoration"
        if image["Architecture"] != "amd64" or image["Os"] != "linux":
            raise RuntimeError("Release image is not linux/amd64: " + name)
        records.append({"service": name, "from": c["Image"], "to": image["Id"], "tag": tag, "reason": reason})
        c["Image"], c["ReleaseTag"] = image["Id"], tag
        print("Release selection " + name + " -> " + tag + " " + image["Id"], flush=True)
    runtime, runtime_tag = built["runtime"]
    metadata = json.loads((semantic_cache / "SEMANTIC.json").read_text())
    recipe = ROOT / "offline/Dockerfile.semantic-release"
    key = hashlib.sha256((runtime["Id"] + json.dumps(metadata, sort_keys=True) + sha(recipe)).encode()).hexdigest()[:20]
    tag = "mice-offline-release/semantic:" + key
    found = subprocess.run(["docker", "image", "inspect", tag], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if found.returncode:
        context = Path(work) / "semantic-context"
        context.mkdir()
        for name in ("wheels", "models"):
            shutil.copytree(semantic_cache / name, context / name, copy_function=os.link)
        for name in ("SEMANTIC.json", "requirements.semantic.lock"):
            shutil.copy2(semantic_cache / name, context / name)
        shutil.copy2(recipe, context / "Dockerfile")
        print("Creating separate Semantic image from local wheelhouse and ONNX cache: " + tag, flush=True)
        with (Path(work) / "semantic-build.log").open("wb") as log:
            run(["docker", "build", "--pull=false", "--network=none", "--build-arg", "RUNTIME_IMAGE=" + runtime["Id"],
                 "-t", tag, str(context)], stdout=log, env={**os.environ, "DOCKER_BUILDKIT": "0"})
    image = query(["docker", "image", "inspect", tag])[0]
    c = selected["semantic"]
    records.append({"service": "semantic", "from": None, "to": image["Id"], "tag": tag,
                    "reason": "Native semantic worker; local wheelhouse and pinned FastEmbed ONNX checkpoint"})
    c["Image"], c["ReleaseTag"] = image["Id"], tag
    print("Release selection semantic -> " + tag + " " + image["Id"], flush=True)
    return selected, records, identity