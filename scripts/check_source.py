"""Fast source-only checks. No application imports, package installs or services."""
import json
from pathlib import Path
import subprocess
import sys
import tomllib


def main():
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    counts = dict(python=0, bash=0, javascript=0, json=0, toml=0)
    errors = []
    for raw in tracked:
        if not raw:
            continue
        path = Path(raw.decode("utf-8", errors="surrogateescape"))
        if not path.is_file() or path.is_symlink():
            continue
        kind = None
        try:
            if path.suffix == ".py":
                kind = "python"
                compile(path.read_bytes(), str(path), "exec")
            elif path.suffix == ".sh":
                kind = "bash"
                subprocess.run(["bash", "-n", str(path.resolve())], check=True, capture_output=True)
            elif path.suffix in (".js", ".cjs", ".mjs") and "vendor" not in path.parts:
                kind = "javascript"
                subprocess.run(["node", "--check", str(path.resolve())], check=True, capture_output=True)
            elif path.suffix == ".json" and (path.parts[0] in ("app", "config") or path.name in ("package.json", "job.example.json")):
                kind = "json"
                json.loads(path.read_text(encoding="utf-8-sig"))
            elif path.name == "pyproject.toml":
                kind = "toml"
                tomllib.loads(path.read_text(encoding="utf-8"))
            if kind:
                counts[kind] += 1
        except (SyntaxError, ValueError, OSError, subprocess.CalledProcessError) as exc:
            detail = exc.stderr.decode(errors="replace").strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            errors.append(f"{path}: {detail}")
    for error in errors:
        print(error, file=sys.stderr)
    print("Source checks:", ", ".join(f"{key}={value}" for key, value in counts.items()))
    print(f"Errors: {len(errors)}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
