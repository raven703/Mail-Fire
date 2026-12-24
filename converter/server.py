"""Single-slot, secret-free Office conversion broker on an internal network."""
import os
import hashlib
import signal
from collections import OrderedDict
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from validation import validate_document


# Single-slot server; bounded exact conversion cache, never cache failures.
CACHE = OrderedDict()
CACHE_LIMIT = 32 * 1024**2
MODERN = {"doc": "docx", "xls": "xlsx", "ppt": "pptx"}


class Handler(BaseHTTPRequestHandler):
    def converted(self, data, target):
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf" if target == "pdf" else "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/resources":
            try:
                result = subprocess.run(
                    ["sh", "/run/mice-resource-probe.sh", "print"],
                    capture_output=True, timeout=3, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(result.stdout)))
            self.end_headers()
            self.wfile.write(result.stdout)
            return
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def do_POST(self):
        url = urlsplit(self.path)
        ext = parse_qs(url.query).get("ext", [""])[0]
        requested = parse_qs(url.query).get("target", ["pdf"])[0]
        try:
            if requested not in {"pdf", "modern"} or requested == "modern" and ext not in MODERN:
                raise ValueError("Unsupported conversion target")
            target = MODERN[ext] if requested == "modern" else "pdf"
            size = int(self.headers.get("Content-Length", "0"))
            if url.path != "/convert" or ext not in {"doc", "docx", "xls", "xlsx", "ppt", "pptx"}:
                raise ValueError("Unsupported format")
            if not 0 < size <= 20 * 1024**2:
                raise ValueError("Size limit")
            self.connection.settimeout(75)
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("Truncated request")
            validate_document(data, ext)
            key = (ext, target, hashlib.sha256(data).digest())
            if key in CACHE:
                CACHE.move_to_end(key)
                self.converted(CACHE[key], target)
                return
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                profile = root / "profile" / "user"
                profile.mkdir(parents=True)
                # Disable macros and updating document links, including embedded documents.
                (profile / "registrymodifications.xcu").write_text('''<?xml version="1.0"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>2</value></prop></item>
</oor:items>''')
                source = root / ("document." + ext)
                source.write_bytes(data)
                process = subprocess.Popen(["libreoffice", "-env:UserInstallation=" + (root / "profile").as_uri(),
                                "--headless", "--nologo", "--nodefault", "--norestore", "--convert-to",
                                target, "--outdir", directory, str(source)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={"HOME": directory, "PATH": os.defpath}, start_new_session=True)
                try:
                    if process.wait(timeout=60):
                        raise ValueError("Office conversion failed")
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                result = root / ("document." + target)
                if result.stat().st_size > 20 * 1024**2:
                    raise ValueError("Output limit")
                data = result.read_bytes()
                if target != "pdf":
                    validate_document(data, target)
                    while CACHE and (len(CACHE) >= 128 or sum(map(len, CACHE.values())) + len(data) > CACHE_LIMIT):
                        CACHE.popitem(last=False)
                    CACHE[key] = data
                self.converted(data, target)
        except Exception:
            self.send_error(422, "Conversion unavailable")

    def log_message(self, *args):
        pass


HTTPServer(("0.0.0.0", 8091), Handler).serve_forever()
