"""Linux parser subprocess: resource limits, empty environment and denied network syscalls."""

import base64
import ctypes
import ctypes.util
import errno
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile

from app.config import settings
from app.ocr_limits import cpu_seconds, wall_seconds


def restrict(scan=False, unified=False, analysis=False, ocr=False):
    loopback_only = (settings().ocr_backend == "surya"
                     and os.environ.get("MICE_SURYA_LOOPBACK_ONLY") == "1")
    if loopback_only:
        # Fail closed unless the container has an isolated loopback-only netns.
        # Seccomp cannot inspect sockaddr pointers; never merely allow connect
        # on an ordinary service network and call it loopback isolation.
        from pathlib import Path
        interfaces = {p.name for p in Path("/sys/class/net").iterdir()}
        if interfaces != {"lo"} or os.getuid() == 0:
            raise RuntimeError("Surya loopback requires nonroot Docker network none")
        status = Path("/proc/self/status").read_text()
        capabilities = next(line.split()[1] for line in status.splitlines() if line.startswith("CapEff:"))
        if int(capabilities, 16):
            raise RuntimeError("Surya loopback requires all capabilities dropped")
    provider = settings().ocr_backend
    cpu_limit = cpu_seconds(provider) if ocr and provider != "disabled" else 1200 if provider == "surya" else 90
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
    # Preserve existing static-scan address-space and cgroup protections.
    address_limit = (8 if scan or ocr else 3) * 1024**3
    if settings().ocr_backend == "surya":
        address_limit = 24 * 1024**3
    if analysis:
        # Main per-message process only; helpers keep their separate limits.
        limit_mib = int(os.environ.get("MICE_SANDBOX_ADDRESS_LIMIT_MIB", "1024"))
        if not 512 <= limit_mib <= 8192:
            raise ValueError("Invalid per-message address-space limit")
        address_limit = limit_mib * 1024**2
    resource.setrlimit(resource.RLIMIT_AS, (address_limit, address_limit))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024**2, 128 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    library = ctypes.util.find_library("seccomp")
    if not library:
        raise RuntimeError("libseccomp is required; refusing unsafe parsing")
    lib = ctypes.CDLL(library)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Cannot initialize seccomp")
    try:
        blocked = (
            "socket",
            "socketpair",
            "connect",
            "bind",
            "listen",
            "accept",
            "accept4",
            "ptrace",
            "mount",
            "unshare",
            "setns",
            "process_vm_readv",
            "process_vm_writev",
        )
        if loopback_only:
            blocked = tuple(name for name in blocked if name not in {
                "socket", "socketpair", "connect", "bind", "listen", "accept", "accept4"})
        if unified:
            blocked += ("setsid", "setpgid", "pidfd_open", "pidfd_getfd", "pidfd_send_signal",
                        "io_uring_setup", "io_uring_enter", "io_uring_register",
                        "kill", "tkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo",
                        "process_madvise", "process_mrelease", "kcmp", "prlimit64",
                        "setpriority", "sched_setparam", "sched_setscheduler",
                        "sched_setaffinity", "sched_setattr", "migrate_pages", "move_pages",
                        "reboot", "kexec_load", "kexec_file_load", "bpf", "perf_event_open")
            # tgkill is required by threaded runtimes (Go included). Compare its
            # target TGID to the calling process at runtime; an inherited filter
            # with a fixed parent's PID would break exec'ed Go helpers. Until a
            # trusted helper supervisor exists, fail closed rather than allow
            # cross-process thread signals.
            blocked += ("tgkill",)
        for name in blocked:
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, number, 0) != 0:
                raise RuntimeError("Cannot install seccomp rule")
        if lib.seccomp_load(context) != 0:
            raise RuntimeError("Cannot load seccomp policy")
    finally:
        lib.seccomp_release(context)


def call(operation, data, name=""):
    if not settings().parser_url:
        return local_call(operation, data, name)
    import httpx

    with httpx.Client(timeout=settings().analysis_timeout + 15, trust_env=False) as client:
        with client.stream(
            "POST",
            settings().parser_url + "/parse",
            json={"operation": operation, "data": base64.b64encode(data).decode(), "name": name},
        ) as response:
            response.raise_for_status()
            payload = bytearray()
            for chunk in response.iter_bytes():
                if len(payload) + len(chunk) > settings().parser_response_bytes:
                    raise ValueError("Parser response limit")
                payload.extend(chunk)
            output = json.loads(payload)
    if operation == "mail":
        for attachment in output["attachments"]:
            attachment[2] = base64.b64decode(attachment[2], validate=True)
    return output


def local_call(operation, data, name="", *, provider=None, force_ocr=False, isolated=False, timeout=None, options=None):
    if operation == 'regex':
        from app.analysis_ipc import helper_gateway
        if helper_gateway is not None:
            return helper_gateway(operation, data, name)
    payload = json.dumps(
        {"operation": operation, "data": base64.b64encode(data).decode(), "name": name,
         "force_ocr": force_ocr, "options": options or {}}
    ).encode()
    with tempfile.TemporaryDirectory(prefix="mailfire-parser-") as directory:
        env = {
            "MICE_LANDLOCK_ALLOW_FALLBACK": os.environ.get("MICE_LANDLOCK_ALLOW_FALLBACK", "false"),
            "PATH": os.path.dirname(sys.executable) + ":/usr/local/bin:/usr/bin:/bin",
            "HOME": directory,
            "TMPDIR": directory,
            "PYTHONPATH": str(__import__("pathlib").Path(__file__).resolve().parent.parent),
            "OPENBLAS_NUM_THREADS": "1" if isolated else "4",
            "OMP_NUM_THREADS": "1" if isolated else "4",
            "OCR_BACKEND": provider or settings().ocr_backend,
            "OCR_MODEL_ROOT": settings().ocr_model_root,
            **({'MICE_ISOLATED_HELPER': 'true'} if isolated else {}),
        }
        engine = env["OCR_BACKEND"]
        # A connected, operation-specific IPC channel; the child still cannot
        # create sockets or access the converter network itself.
        relay = operation in {"extract", "extract_native", "ocr_page"}
        if relay:
            import socket
            parent_channel, child_channel = socket.socketpair()
            env["MICE_LEGACY_HELPER_FD"] = str(child_channel.fileno())
        ocr = operation in {"extract", "ocr_page"} and engine in {"rapidocr", "tesseract", "surya"}
        if ocr:
            key = f"MICE_OCR_{engine.upper()}_CPU_SECONDS"
            env[key] = str(min(cpu_seconds(engine), (options or {}).get("cpu_budget", cpu_seconds(engine))))
            env["MICE_OCR_PROCESS_WALL_SECONDS"] = str(min(wall_seconds(engine), timeout or wall_seconds(engine)))
            env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", OMP_THREAD_LIMIT="1")
        if env["OCR_BACKEND"] == "surya":
            # Fixed trusted path for upstream backend executables.
            env["PATH"] += ":/opt/llama"
        for key in ("TORCH_DEVICE", "DETECTOR_MODEL_CHECKPOINT", "RECOGNITION_MODEL_CHECKPOINT",
                    "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "DISABLE_TQDM",
                    "SURYA_INFERENCE_BACKEND", "SURYA_GGUF_LOCAL_MODEL_PATH",
                    "SURYA_GGUF_LOCAL_MMPROJ_PATH", "SURYA_INFERENCE_TIMEOUT_SECONDS",
                    "SURYA_INFERENCE_PARALLEL", "LLAMA_CPP_BINARY", "LLAMA_CPP_NGL",
                    "LLAMA_CPP_NO_MMPROJ_OFFLOAD"):
            if key in os.environ:
                env[key] = os.environ[key]
        if env["OCR_BACKEND"] == "surya" and os.environ.get("MICE_SURYA_LOOPBACK_ONLY") == "1":
            env["MICE_SURYA_LOOPBACK_ONLY"] = "1"
        with tempfile.TemporaryFile() as output_file, tempfile.TemporaryFile() as error_file:
            lifetime_read, lifetime_write = os.pipe()
            try:
                process = subprocess.Popen(
                    [sys.executable, "-m", "app.helper_guardian", str(lifetime_read)] if isolated else [sys.executable, "-m", "app.sandbox"],
                    stdin=subprocess.PIPE,
                    stdout=output_file,
                    stderr=error_file,
                    env=env,
                    cwd=directory,
                    close_fds=True,
                    pass_fds=tuple(([lifetime_read] if isolated else []) + ([child_channel.fileno()] if relay else [])),
                    start_new_session=True,
                )
            except BaseException:
                os.close(lifetime_write)
                if relay:
                    try:
                        parent_channel.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    parent_channel.close()
                    child_channel.close()
                raise
            finally:
                os.close(lifetime_read)
            started = __import__("time").monotonic()
            if relay:
                child_channel.close()
                import threading
                from app.legacy_office import serve_helper
                helper = threading.Thread(target=serve_helper, args=(parent_channel,), daemon=True)
                helper.start()
            try:
                maximum = 2 if operation == 'regex' else 35 if operation in {'secrets', 'secrets_batch'} else wall_seconds(engine) if ocr else settings().analysis_timeout
                process.communicate(payload, timeout=maximum if timeout is None else min(maximum, max(.001, timeout)))
            finally:
                # Trusted owner kills the entire helper group, including escaped
                # subprocess lifetime after successful root exit or timeout.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                os.close(lifetime_write)
                if relay:
                    parent_channel.close()
                    helper.join(timeout=1)
                runtime = __import__("time").monotonic() - started
                if ocr and (process.returncode or runtime >= 20):
                    __import__("logging").getLogger(__name__).warning("OCR helper backend=%s operation=%s runtime=%.3fs exit=%s", engine, operation, runtime, process.returncode)
            result = process
            output_file.seek(0)
            output_bytes = output_file.read(settings().parser_response_bytes + 1)
    if result.returncode:
        __import__("logging").getLogger(__name__).warning("Parser helper failed backend=%s operation=%s exit=%d", env["OCR_BACKEND"], operation, result.returncode)
        raise RuntimeError("Parser sandbox failed")
    if len(output_bytes) > settings().parser_response_bytes:
        raise ValueError("Parser output limit")
    output = json.loads(output_bytes)
    if isinstance(output, dict) and output.get("error"):
        if output["error"] == "MemoryError":
            raise MemoryError("Parser sandbox memory limit")
        raise ValueError(output["error"])
    if operation == "mail":
        for attachment in output["attachments"]:
            attachment[2] = base64.b64decode(attachment[2], validate=True)
    return output


def main():
    # Keep stdout exclusively for the JSON protocol, including native library
    # diagnostics emitted to file descriptor 1 during processing.
    sys.stdout.flush()
    protocol_fd = os.dup(1)
    with os.fdopen(protocol_fd, "w", encoding="utf-8") as protocol:
        os.dup2(2, 1)
        _main(protocol)


def _main(protocol):
    request = json.loads(sys.stdin.buffer.read(70 * 1024**2))
    isolated = os.environ.get('MICE_ISOLATED_HELPER') == 'true'
    landlock_active = None
    if isolated:
        from app.analysis_isolation import confine
        landlock_active = confine(os.getcwd())
    restrict(scan=request.get("operation") in {"scan", "scan_configured", "extract", "secrets", "secrets_batch"}, unified=isolated, ocr=request["operation"] in {"extract", "ocr_page"})
    if "MICE_LEGACY_HELPER_FD" in os.environ:
        import socket
        from app import analysis_ipc
        channel = socket.socket(fileno=int(os.environ.pop("MICE_LEGACY_HELPER_FD")))
        def legacy_helper(operation, data, name=""):
            if operation != "legacy_office":
                raise ValueError("Unsupported helper operation")
            analysis_ipc.send(channel, {"operation": operation, "data": base64.b64encode(data).decode(), "name": name})
            return analysis_ipc.receive(channel)
        analysis_ipc.helper_gateway = legacy_helper
    data = base64.b64decode(request["data"], validate=True)
    try:
        if request["operation"] == "probe":
            import socket

            try:
                socket.socket()
            except PermissionError:
                from pathlib import Path

                sensitive = {}
                for path in ("/app/.env", "/var/run/docker.sock", "/imports", "/var/lib/postgresql/data"):
                    sensitive[path] = Path(path).exists()
                output = {
                    "network_denied": True,
                    "landlock_active": landlock_active,
                    "database_secret": os.getenv("DATABASE_URL"),
                    "sensitive_paths": sensitive,
                    "uid": os.getuid(),
                }
            else:
                raise RuntimeError("Network unexpectedly allowed")
        elif request["operation"] == "regex":
            from app.categories import safe_regex

            output = []
            for match in safe_regex(request["name"]).finditer(data.decode()):
                output.append([match.start(), match.end()])
                if len(output) >= 10:
                    break
        elif request["operation"] == "dataset_import":
            from app.datasets import parse_dataset

            payload = json.loads(data)
            output = {"rows": parse_dataset(payload["text"].encode(), payload["name"], payload["category_map"])}
        elif request["operation"] == "upload_members_partial":
            from app.uploads import inspect_archive

            output = inspect_archive(data, request["name"])
            output["members"] = [[name, base64.b64encode(value).decode()]
                                 for name, value in output["members"]]
        elif request["operation"] == "upload_members":
            from app.uploads import upload_members

            output = {"members": [
                [name, base64.b64encode(value).decode()]
                for name, value in upload_members(data, request["name"])
            ]}
        elif isolated and request["operation"] == "secrets_batch":
            from app.secret_scan import scan_batch
            output = scan_batch(data)
        elif request["operation"] == "secrets":
            from app.secret_scan import scan
            output = scan(data)
        elif request["operation"] in {"scan", "scan_configured"}:
            from app.advanced_detectors import static_scan

            if request["operation"] == "scan_configured":
                configured = json.loads(data)
                engines = configured["engines"]
                if set(engines) != {"static_files", "secrets"} or any(type(v) is not bool for v in engines.values()):
                    raise ValueError("Invalid scan engines")
                extracted_text = configured.get("extracted_text")
                if extracted_text is not None and not isinstance(extracted_text, str):
                    raise ValueError("Invalid extracted text")
                output = static_scan(base64.b64decode(configured["data"], validate=True), configured["name"],
                                     engines=engines, extracted_text=extracted_text)
            else:
                output = static_scan(data, request["name"])
        elif request["operation"] == "detection_evidence":
            from app.detection_evidence import analyze

            output = analyze(json.loads(data))
        elif request["operation"] == "detect":
            from app.advanced_detectors import pii
            from app.detectors import VERSION, detect

            text = data.decode("utf-8")
            output = {"findings": detect(text) + pii(text), "version": VERSION}
        elif request["operation"] in {"mail", "attachment_manifest"}:
            from app.mail import parse_mail

            output = parse_mail(data)
            if request["operation"] == "attachment_manifest":
                from app.attachment_results import identity
                output = {"attachments": [identity(name, mime, value)
                                          for name, mime, value in output["attachments"]],
                          "max_archive_depth": settings().max_archive_depth}
            else:
                output["attachments"] = [
                    [name, mime, base64.b64encode(value).decode()] for name, mime, value in output["attachments"]
                ]
        elif request["operation"] == "visual_pages":
            from app.visual_pages import render
            output = render(data, request["name"])
        elif request["operation"] == "preview":
            from app.document_preview import render

            output = render(data, request["name"])
        elif request["operation"] == "ocr_page":
            from app.ocr_pages import run

            output = run(data, request["name"], request["options"])
        elif request["operation"] in {"extract", "extract_native"}:
            from app.extraction import extract

            text, status, details = extract(
                data, request["name"], use_ocr=request["operation"] != "extract_native",
                force_ocr=request.get("force_ocr") is True,
            )
            output = {"text": text, "status": status, "details": details}
        else:
            raise ValueError("Unknown sandbox operation")
    except Exception as exc:
        output = {"error": type(exc).__name__}
    encoded = json.dumps(output)
    if len(encoded.encode()) > settings().parser_response_bytes:
        raise ValueError("Parser response limit")
    protocol.write(encoded)


if __name__ == "__main__":
    main()
