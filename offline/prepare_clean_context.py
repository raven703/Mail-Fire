"""Prepare a minimal working-revision context; print builds, never execute them.

This intentionally is NOT part of build.sh: release image changes must be reviewed
separately from the read-only distribution export.
"""
import argparse
import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path

from build_bundle import ROOT, discover, query, sha

DIRECTORIES = ("app", "mice", "identity", "records", "pipeline", "policy_engine", "templates", "static", "config/rulepacks")
SCRIPTS = ("native_resource_probe.sh", "native_offline.py", "rulepacks.py")
FORBIDDEN = {".git", ".venv", "__pycache__", "test-data", "tests", "Trainer", "datasets",
             "dataset", "reports", "evaluation", "wandb", "mlruns", "checkpoints"}


def allowed(path):
    return not any(part in FORBIDDEN or part.startswith(("benchmark", "results")) for part in path.parts) and not (
        path.name.startswith("test_") or path.name.endswith(("_test.py", ".pyc", ".eml", ".msg", ".mbox"))
        or path.name in {"tests.py", "training.json", "trainer_state.json"}
    )


def copy_context(source, destination):
    files = [source / "manage.py", source / "requirements.django.lock"]
    for directory in DIRECTORIES:
        folder = source / directory
        if not folder.is_dir():
            raise RuntimeError("Missing working source directory: " + directory)
        for path in folder.rglob("*"):
            relative = path.relative_to(source)
            if not allowed(relative):
                continue
            if path.is_symlink():
                raise RuntimeError("Symlink in working source: " + str(relative))
            if path.is_file():
                files.append(path)
    files += [source / "scripts" / name for name in SCRIPTS]
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Missing/unsafe required source file: " + str(path))
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def prepare(project, output):
    project, containers = discover(project)
    source = Path(containers["web"]["Config"]["Labels"]["com.docker.compose.project.working_dir"])
    output.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="clean-context-", dir=output))
    try:
        copy_context(source, destination)
        shutil.copy2(ROOT / "offline/Dockerfile.clean", destination / "Dockerfile")
        shutil.copy2(ROOT / ".dockerignore", destination / ".dockerignore")
        images = {key: query(["docker", "image", "inspect", tag])[0]["Id"] for key, tag in {
            "base": "ghcr.io/astral-sh/uv:python3.12-bookworm-slim",
            "runtime_dependencies": "mice-runtime:latest", "neural_dependencies": "mice-neural:latest"}.items()}
        metadata = {"source": str(source), "project": project, "images": images,
                    "files": {p.relative_to(destination).as_posix(): sha(p)
                              for p in sorted(destination.rglob("*")) if p.is_file()}}
        (destination / "BUILD.json").write_text(json.dumps(metadata, indent=2))
        print("Prepared working-source snapshot (including local fixes):", destination)
        print("Review BUILD.json. Commands below CREATE ONLY NEW offline tags; they were NOT executed:")
        for kind in ("runtime", "neural"):
            args = ["docker", "build", "--pull=false", "--network=none",
                    "--build-arg", "BASE_IMAGE=" + images["base"],
                    "--build-arg", "DEPENDENCY_IMAGE=" + images[kind + "_dependencies"],
                    "-t", "mice-offline-" + kind + ":clean-" + str(os.getpid()), str(destination)]
            print(shlex.join(args))
        return destination
    except Exception:
        shutil.rmtree(destination)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="mice")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/clean-contexts")
    args = parser.parse_args()
    prepare(args.project, args.output.resolve())