"""Host-side unit tests; no Docker daemon and no production .env."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import apply_performance as p


VALUES = dict(zip(p.KEYS, (True, 5, 5, 4096, 21504, 5.0, 4096, 5.0)))
HOST = {"memory_mib": 30720, "cpus": 16}


def test_budget_and_host_validation():
    result = p.validate(VALUES, HOST)
    assert result["MICE_PARSER_MEMORY"] == "21504m"
    assert result["MICE_ANALYSIS_CPUS"] == "5.0"
    for changes in ({"MICE_PARSER_MEMORY": 21503}, {"MICE_ANALYSIS_CONCURRENCY": 6},
                    {"MICE_SANDBOX_ADDRESS_LIMIT_MIB": 8193}, {"MICE_PARSER_CPUS": True}):
        with pytest.raises(ValueError):
            p.validate(VALUES | changes, HOST)
    with pytest.raises(ValueError):
        p.validate(VALUES, HOST | {"memory_mib": 24576})
    with pytest.raises(ValueError):
        p.validate(VALUES, HOST | {"cpus": 4})


def config_fixture(values):
    return {"services": {
        "web": {"image": "mice-runtime:123456789abc", "pull_policy": "never", "environment": {**values, "SECRET": "unchanged"}},
        "parser": {"image": "mice-parser:123456789abc", "pull_policy": "never",
                   "environment": {"MICE_PARSER_CONCURRENCY": values["MICE_PARSER_CONCURRENCY"]},
                   "mem_limit": p.limit_bytes(values["MICE_PARSER_MEMORY"]), "cpus": float(values["MICE_PARSER_CPUS"])},
        "analysis": {"image": "mice-runtime:123456789abc", "pull_policy": "never",
                     "environment": {"MICE_ANALYSIS_CONCURRENCY": values["MICE_ANALYSIS_CONCURRENCY"]},
                     "mem_limit": p.limit_bytes(values["MICE_ANALYSIS_MEMORY"]), "cpus": float(values["MICE_ANALYSIS_CPUS"])},
        "db": {"image": "postgres:17"}, "rabbitmq": {"image": "rabbitmq:4"},
    }}


def test_compose_proof_only_allows_performance_changes():
    desired = p.validate(VALUES, HOST)
    old = config_fixture(p.validate(VALUES | {"MICE_PARSER_MEMORY": 3072, "MICE_PARSER_CONCURRENCY": 2,
        "MICE_ANALYSIS_CONCURRENCY": 2, "MICE_SANDBOX_ADDRESS_LIMIT_MIB": 1024}, HOST))
    new = config_fixture(desired)
    assert p.changed_services(old, new, desired) == {"web", "parser", "analysis"}
    new["services"]["web"]["environment"]["SECRET"] = "modified"
    with pytest.raises(ValueError):
        p.changed_services(old, new, desired)


def test_portable_json_synchronizes_only_allowlisted_resources(tmp_path, monkeypatch):
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\n")
    doc = config_fixture(p.validate(VALUES, HOST))
    for name in ("web", "analysis"):
        doc["services"][name]["environment"]["MICE_ANALYSIS_CONCURRENCY"] = "1"
    doc["services"]["parser"]["environment"]["MICE_PARSER_CONCURRENCY"] = "1"
    compose.write_text(json.dumps(doc))
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    _, cfg = p.candidate(tmp_path, p.validate(VALUES, HOST))
    new = json.loads(cfg.read_text())
    assert p.limit_bytes(new["services"]["parser"]["mem_limit"]) == 21504 * p.MIB
    assert float(new["services"]["analysis"]["cpus"]) == 5.0
    assert new["services"]["analysis"]["environment"]["MICE_ANALYSIS_CONCURRENCY"] == "5"
    assert new["services"]["web"]["environment"]["MICE_ANALYSIS_CONCURRENCY"] == "5"
    assert new["services"]["parser"]["environment"]["MICE_PARSER_CONCURRENCY"] == "5"
    assert new["services"]["web"]["environment"]["SECRET"] == "unchanged"
    assert new["services"]["db"] == doc["services"]["db"]
    assert json.loads(compose.read_text()) == doc


@pytest.mark.parametrize("memory", [2048, 4096])
def test_five_slots_with_exact_budget(memory):
    values = VALUES | {"MICE_SANDBOX_ADDRESS_LIMIT_MIB": memory,
                       "MICE_PARSER_MEMORY": 5 * memory + 1024}
    p.validate(values, HOST)
    with pytest.raises(ValueError):
        p.validate(values | {"MICE_PARSER_MEMORY": 5 * memory + 1023}, HOST)


def test_override_and_old_request_rejected():
    desired = p.validate(VALUES, HOST)
    old, new = config_fixture(desired), config_fixture(desired)
    new["services"]["parser"]["mem_limit"] = 3 * 1024**3
    with pytest.raises(ValueError, match="override"):
        p.changed_services(old, new, desired)
    with pytest.raises(ValueError, match="save settings again"):
        p.validate({k: VALUES[k] for k in p.KEYS[:4]}, HOST)


def test_stopped_migration_service_shared_environment_is_not_recreated():
    values = p.validate(VALUES, HOST)
    old, new = config_fixture(values), config_fixture(values)
    old["services"]["migrate"] = {"environment": {"MICE_PARSER_CONCURRENCY": "2"}}
    new["services"]["migrate"] = {"environment": {"MICE_PARSER_CONCURRENCY": "5"}}
    assert p.changed_services(old, new, values) == set()


def test_base_preserves_override_and_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "ROOT", tmp_path)
    (tmp_path / "compose.override.yaml").touch()
    args = p.base(tmp_path / "private.env", tmp_path / "compose.yaml")
    assert args[-2:] == ["-f", tmp_path / "compose.override.yaml"]
    assert args[args.index("--env-file") + 1] == tmp_path / "private.env"


def test_explicit_apply_verifies_runtime_and_preserves_order(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "ROOT", tmp_path)
    monkeypatch.setattr(p, "ENV", tmp_path / ".env")
    monkeypatch.setattr(p, "COMPOSE", tmp_path / "compose.yaml")
    monkeypatch.setattr(p, "STATE", tmp_path)
    p.ENV.write_text("SECRET=keep\n")
    p.COMPOSE.write_text("services: {}\n")
    values = p.validate(VALUES, HOST)
    old = config_fixture(values)
    old["services"]["parser"]["mem_limit"] = 3 * 1024**3
    new = config_fixture(values)
    started = []

    def rows(name):
        spec = (new if name in started else old)["services"][name]
        return [{"Image": "sha256:test", "Config": {"Env": [k + "=" + v for k, v in spec["environment"].items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0) * 10**9)}}]

    with patch.object(p, "running", return_value=set(old["services"])), \
         patch.object(p, "base", return_value=[]), \
         patch.object(p, "config", side_effect=[old, new, new]), \
         patch.object(p, "inspect_service", side_effect=rows), \
         patch.object(p, "run", return_value="sha256:test") as run, \
         patch.object(p, "start", side_effect=started.append):
        assert p.apply(values) == 1
    assert started == ["parser"]
    assert "SECRET=keep" in p.ENV.read_text()
    assert "MICE_PARSER_MEMORY=21504m" in p.ENV.read_text()
    assert p.COMPOSE.read_text() == "services: {}\n"
    assert any("stop" in call.args for call in run.call_args_list)
    assert not (tmp_path / "performance-in-progress").exists()


def test_candidate_env_beats_stale_shell_and_project_env(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate.env"
    candidate.write_text("MICE_ANALYSIS_CONCURRENCY=5\nMICE_PARSER_CONCURRENCY='5'\nSECRET=not-exported\n")
    monkeypatch.setenv("MICE_ANALYSIS_CONCURRENCY", "1")
    monkeypatch.setenv("MICE_PARSER_CONCURRENCY", "1")
    with patch.object(p.subprocess, "run") as call:
        p.run("docker", "compose", "--env-file", candidate, "config", capture=True)
    env = call.call_args.kwargs["env"]
    assert env["MICE_ANALYSIS_CONCURRENCY"] == env["MICE_PARSER_CONCURRENCY"] == "5"
    assert env.get("SECRET") != "not-exported"


def test_legacy_override_owned_only(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "ROOT", tmp_path)
    override = tmp_path / "compose.override.yaml"
    override.write_text(p.LEGACY_OVERRIDE + json.dumps({"services": {
        "parser": {"environment": {"MICE_PARSER_CONCURRENCY": "1"}, "mem_limit": "3g", "cpus": 2}}}))
    original = override.read_bytes()
    target = p.candidate_override(tmp_path, p.validate(VALUES, HOST))
    new = json.loads(target.read_text()[len(p.LEGACY_OVERRIDE):])
    assert new["services"]["parser"]["environment"]["MICE_PARSER_CONCURRENCY"] == "5"
    assert new["services"]["parser"]["mem_limit"] == "21504m"
    assert override.read_bytes() == original
    override.write_text("services: {}\n")
    assert p.candidate_override(tmp_path, p.validate(VALUES, HOST)) == override


def test_old_timer_is_inert(monkeypatch):
    monkeypatch.setattr(p.sys, "argv", ["apply_performance.py"])
    with patch.object(p, "once") as once:
        p.main()
    once.assert_not_called()


def test_explicit_command_refuses_active_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE", tmp_path)
    with patch.object(p, "saved_values", return_value=VALUES), \
         patch.object(p, "host_resources", return_value=HOST), \
         patch.object(p, "jobs_running", return_value=True), \
         patch.object(p, "publish_status"), patch.object(p, "apply") as apply:
        with pytest.raises(ValueError, match="активные задания"):
            p.once()
    apply.assert_not_called()


def test_saved_file_only_not_database_queue():
    with patch.object(p, "web_python", return_value=json.dumps({"version": 1, "values": VALUES})) as web:
        assert p.saved_values() == VALUES
    assert "performance.json" in web.call_args.args[0]
    with patch.object(p, "web_python", return_value="null"):
        with pytest.raises(ValueError, match="Сначала сохраните"):
            p.saved_values()


def test_env_preserves_comments_secrets_and_duplicate_assignments(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "ENV", tmp_path / ".env")
    monkeypatch.setattr(p, "COMPOSE", tmp_path / "compose.yaml")
    p.COMPOSE.write_text("services: {}\n")
    original = ("# user settings\r\nSECRET='keep # secret'\r\n"
                "export MICE_ANALYSIS_CONCURRENCY = '1'  # keep concurrency note\r\n"
                'MICE_ANALYSIS_CONCURRENCY="1" # duplicate\r\nOTHER=value\r\n')
    p.ENV.write_bytes(original.encode())
    env, _ = p.candidate(tmp_path, p.validate(VALUES, HOST))
    assert env.read_bytes().startswith(original.replace("'1'", "5").replace('"1"', "5").encode())
    assert env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("memory", [2048, 4096])
@pytest.mark.parametrize("portable", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_real_compose_candidate(tmp_path, monkeypatch, memory, portable, legacy):
    import subprocess
    source = subprocess.check_output(
        ["git", "show", ("origin/main" if legacy else "HEAD") + ":compose.yaml"], text=True)
    import re
    # Synthetic values only; never read the installation .env or contact Docker.
    required = re.findall(r"\$\{([A-Z_0-9]+):\?", source)
    env = tmp_path / ".env"
    env.write_text("".join(key + "=test-only\n" for key in required)
                   + "MICE_UNIFIED_ANALYSIS_ENABLED=true\nMICE_ANALYSIS_CONCURRENCY=1\nMICE_PARSER_CONCURRENCY=1\n")
    compose = tmp_path / "compose.yaml"
    compose.write_text(source)
    monkeypatch.setattr(p, "ROOT", tmp_path)
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    old = p.config(p.base())
    if portable:
        # Simulate the old resolved portable Compose with duplicated keys,
        # not just an export of the new source.
        for name in p.LEGACY_SHARED:
            if name in old["services"]:
                old["services"][name].setdefault("environment", {}).update({
                    "MICE_ANALYSIS_CONCURRENCY": "1",
                    "MICE_PARSER_CONCURRENCY": "1",
                    "MICE_SANDBOX_ADDRESS_LIMIT_MIB": "1024",
                })
        compose.write_text(json.dumps(old))
    override = tmp_path / "compose.override.yaml"
    override.write_text('# user override\nservices:\n  web:\n    environment:\n      USER_SETTING: "keep"\n')
    old = p.config(p.base())
    original = compose.read_bytes(), override.read_bytes(), env.read_bytes()
    values = p.validate(VALUES | {"MICE_SANDBOX_ADDRESS_LIMIT_MIB": memory,
                                 "MICE_PARSER_MEMORY": 5 * memory + 1024}, HOST)
    candidate_env, candidate_cfg = p.candidate(tmp_path, values)
    new = p.config(p.base(candidate_env, candidate_cfg))
    assert p.changed_services(old, new, values) == {"web", "parser", "analysis"}
    assert new["services"]["web"]["environment"]["USER_SETTING"] == "keep"
    assert new["services"]["parser"]["environment"]["MICE_PARSER_CONCURRENCY"] == "5"
    assert new["services"]["analysis"]["environment"]["MICE_ANALYSIS_CONCURRENCY"] == "5"
    assert p.limit_bytes(new["services"]["parser"]["mem_limit"]) == (5 * memory + 1024) * p.MIB
    assert (compose.read_bytes(), override.read_bytes(), env.read_bytes()) == original


@pytest.mark.parametrize("fail", [False, True])
def test_apply_repeat_or_rollback(tmp_path, monkeypatch, fail):
    for key, value in (("ROOT", tmp_path), ("STATE", tmp_path),
                       ("ENV", tmp_path / ".env"), ("COMPOSE", tmp_path / "compose.yaml")):
        monkeypatch.setattr(p, key, value)
    values = p.validate(VALUES, HOST)
    p.ENV.write_text("SECRET=keep\n" + "".join(k + "=" + v + "\n" for k, v in values.items()))
    new = config_fixture(values)
    old = json.loads(json.dumps(new))
    if fail:
        old["services"]["parser"]["mem_limit"] = 3 * 1024**3
    p.COMPOSE.write_text(json.dumps(old))
    original = p.ENV.read_bytes(), p.COMPOSE.read_bytes()

    def rows(name):
        spec = old["services"][name]
        return [{"Image": "sha256:test", "Config": {"Env": [k + "=" + v for k, v in spec["environment"].items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0) * 10**9)}}]

    with patch.object(p, "running", return_value=set(old["services"])), \
         patch.object(p, "config", side_effect=[old, new, new]), \
         patch.object(p, "inspect_service", side_effect=rows), \
         patch.object(p, "run", return_value="sha256:test") as run, \
         patch.object(p, "start", side_effect=[RuntimeError("health failure"), None] if fail else None) as start:
        if fail:
            with pytest.raises(RuntimeError, match="health failure"):
                p.apply(values)
            assert start.call_count == 2  # Failed start, then restored parser.
        else:
            assert p.apply(values) == 0
            start.assert_not_called()
        if not fail:
            assert not any("stop" in call.args for call in run.call_args_list)
    assert (p.ENV.read_bytes(), p.COMPOSE.read_bytes()) == original
    assert not (tmp_path / "performance-in-progress").exists()


def test_start_without_pull_flag():
    with patch.object(p, "run") as run, patch.object(p, "inspect_service", return_value=[{
            "State": {"Status": "running"}}]):
        p.start("parser")
    args = run.call_args.args
    assert "--pull" not in args
    assert {"--no-build", "--no-deps", "--force-recreate"} <= set(map(str, args))


def test_performance_file_survives_new_web_process(tmp_path, monkeypatch):
    import subprocess
    import sys
    from records import performance_files
    directory = tmp_path / "exchange"
    monkeypatch.setattr(performance_files, "DIRECTORY", directory)
    performance_files.write("performance.json", {"version": 1, "values": VALUES})
    code = ("import json; from pathlib import Path; from records import performance_files as f; "
            "f.DIRECTORY=Path(" + repr(str(directory)) + "); print(json.dumps(f.read('performance.json')))")
    result = subprocess.check_output([sys.executable, "-c", code], text=True)
    assert json.loads(result)["values"] == VALUES
    assert (directory / "performance.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("key, expected", [
    ("MICE_ANALYSIS_CONCURRENCY", {"analysis", "web"}),
    ("MICE_PARSER_CONCURRENCY", {"parser", "web"}),
    ("MICE_SANDBOX_ADDRESS_LIMIT_MIB", {"parser", "web"}),
    ("MICE_PARSER_CPUS", {"parser", "web"}),
    ("MICE_ANALYSIS_CPUS", {"analysis", "web"}),
    ("MICE_PARSER_MEMORY", {"parser", "web"}),
    ("MICE_ANALYSIS_MEMORY", {"analysis", "web"}),
])
def test_legacy_shared_variables_do_not_recreate_unrelated_services(key, expected):
    desired = p.validate(VALUES, HOST)
    old = config_fixture(desired)
    for name in p.LEGACY_SHARED:
        old["services"][name] = {"environment": {k: desired[k] for k in p.KEYS[:4]}}
    new = json.loads(json.dumps(old))
    for spec in old["services"].values():
        if key in spec.get("environment", {}):
            spec["environment"][key] = "2"
    if key in p.CPU_KEYS:
        name = "parser" if key == "MICE_PARSER_CPUS" else "analysis"
        old["services"][name]["cpus"] = 2
    if key in p.MEMORY_KEYS:
        name = "parser" if key == "MICE_PARSER_MEMORY" else "analysis"
        old["services"][name]["mem_limit"] = 3 * 1024**3
    # Parser's sandbox variable exists in real Compose.
    if key == "MICE_SANDBOX_ADDRESS_LIMIT_MIB":
        old["services"]["parser"]["environment"][key] = "1024"
        new["services"]["parser"]["environment"][key] = desired[key]
    assert p.changed_services(old, new, desired) == expected


def test_routing_switch_is_not_treated_as_numeric_tuning():
    desired = p.validate(VALUES, HOST)
    new = config_fixture(desired)
    for name in ("ingestion", "smtp", "publisher", "beat", "migrate", "neural"):
        new["services"][name] = {"environment": {p.KEYS[0]: "true"}}
    old = json.loads(json.dumps(new))
    for spec in old["services"].values():
        if p.KEYS[0] in spec.get("environment", {}):
            spec["environment"][p.KEYS[0]] = "false"
    assert p.changed_services(old, new, desired) == {
        "web", "ingestion", "smtp", "publisher", "beat", "neural"}


def test_stale_unused_runtime_environment_does_not_trigger_restart(tmp_path, monkeypatch):
    for key, value in (("ROOT", tmp_path), ("STATE", tmp_path),
                       ("ENV", tmp_path / ".env"), ("COMPOSE", tmp_path / "compose.yaml")):
        monkeypatch.setattr(p, key, value)
    values = p.validate(VALUES, HOST)
    p.ENV.write_text("".join(k + "=" + v + "\n" for k, v in values.items()))
    doc = config_fixture(values)
    doc["services"]["neural"] = {"environment": {
        "MICE_ANALYSIS_CONCURRENCY": "5", "MICE_UNIFIED_ANALYSIS_ENABLED": "true"},
        "image": "mice-neural:123456789abc", "pull_policy": "never"}
    p.COMPOSE.write_text(json.dumps(doc))
    def rows(name):
        spec = doc["services"][name]
        env = dict(spec["environment"])
        if name == "neural":
            env["MICE_ANALYSIS_CONCURRENCY"] = "1"
        return [{"Image": "sha256:test", "Config": {"Env": [k+"="+v for k,v in env.items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0)*10**9)}}]
    with patch.object(p, "running", return_value=set(doc["services"])), \
         patch.object(p, "config", return_value=doc), \
         patch.object(p, "inspect_service", side_effect=rows), \
         patch.object(p, "run", return_value="sha256:test") as run, \
         patch.object(p, "start") as start:
        assert p.apply(values) == 0
    start.assert_not_called()
    assert not any("stop" in call.args for call in run.call_args_list)


@pytest.mark.parametrize("sig", [p.signal.SIGINT, p.signal.SIGTERM])
@pytest.mark.parametrize("stage", ["stop", "publish", "start"])
def test_interrupt_after_stop_restores_original_services(tmp_path, monkeypatch, sig, stage):
    for key, value in (("ROOT", tmp_path), ("STATE", tmp_path),
                       ("ENV", tmp_path / ".env"), ("COMPOSE", tmp_path / "compose.yaml"),
                       ("CANCELLED", False)):
        monkeypatch.setattr(p, key, value)
    values = p.validate(VALUES, HOST)
    p.ENV.write_text("SECRET=keep\n")
    old, new = config_fixture(values), config_fixture(values)
    old["services"]["parser"]["mem_limit"] = 3 * p.MIB * 1024
    p.COMPOSE.write_text(json.dumps(old))
    original = p.ENV.read_bytes(), p.COMPOSE.read_bytes()
    original_handler = p.signal.signal(sig, p.request_cancel)
    def rows(name):
        spec = old["services"][name]
        return [{"Image": "sha256:test", "Config": {"Env": [k+"="+v for k,v in spec["environment"].items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0)*10**9)}}]
    def run(*args, **kwargs):
        if "stop" in args and stage == "stop":
            p.os.kill(p.os.getpid(), sig)
        return "sha256:test"
    def config(*args):
        if len(configs) == 1 and stage == "publish":
            p.os.kill(p.os.getpid(), sig)
        return configs.pop(0)
    configs = [old, new, new]
    def started(name):
        if stage == "start" and not p.CANCELLED:
            p.os.kill(p.os.getpid(), sig)
    try:
        with patch.object(p, "running", return_value=set(old["services"])), \
             patch.object(p, "config", side_effect=config), \
             patch.object(p, "inspect_service", side_effect=rows), \
             patch.object(p, "run", side_effect=run), patch.object(p, "start", side_effect=started) as start:
            with pytest.raises(InterruptedError):
                p.apply(values)
        assert start.call_count == (2 if stage == "start" else 1)
    finally:
        p.signal.signal(sig, original_handler)
    assert (p.ENV.read_bytes(), p.COMPOSE.read_bytes()) == original
    assert not (tmp_path / "performance-in-progress").exists()


def test_control_plane_has_shorter_shutdown_timeout():
    assert p.stop_timeout("publisher") == p.stop_timeout("beat") == 30
    assert p.stop_timeout("web") < p.stop_timeout("analysis")
    assert p.stop_timeout("training") == 7500


def test_disabling_unified_checks_pending_analysis():
    with patch.object(p, "web_python", return_value="busy") as web:
        assert p.jobs_running(False)
    assert "kind='analysis.analyze', status='PENDING'" in web.call_args.args[0]
    with patch.object(p, "web_python", return_value="idle") as web:
        assert not p.jobs_running(True)
    assert "status='PENDING'" not in web.call_args.args[0]


def test_rollback_attempts_all_touched_services(tmp_path, monkeypatch):
    for key, value in (("ROOT", tmp_path), ("STATE", tmp_path),
                       ("ENV", tmp_path / ".env"), ("COMPOSE", tmp_path / "compose.yaml")):
        monkeypatch.setattr(p, key, value)
    values = p.validate(VALUES, HOST)
    new = config_fixture(values)
    old = json.loads(json.dumps(new))
    old["services"]["parser"]["mem_limit"] = 3 * 1024**3
    old["services"]["analysis"]["mem_limit"] = 1024**3
    p.ENV.write_text("SECRET=keep\n")
    p.COMPOSE.write_text(json.dumps(old))
    original = p.ENV.read_bytes(), p.COMPOSE.read_bytes()
    def rows(name):
        spec = old["services"][name]
        return [{"Image": "sha256:test", "Config": {"Env": [k+"="+v for k,v in spec["environment"].items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0)*10**9)}}]
    with patch.object(p, "running", return_value=set(old["services"])), \
         patch.object(p, "config", side_effect=[old, new, new]), \
         patch.object(p, "inspect_service", side_effect=rows), \
         patch.object(p, "run", return_value="sha256:test"), \
         patch.object(p, "start", side_effect=[RuntimeError("apply failure"), RuntimeError("rollback parser failure"), None]) as start:
        with pytest.raises(RuntimeError, match="apply failure"):
            p.apply(values)
    assert [call.args[0] for call in start.call_args_list] == ["parser", "parser", "analysis"]
    assert (p.ENV.read_bytes(), p.COMPOSE.read_bytes()) == original
    assert (tmp_path / "performance-in-progress").exists()


@pytest.mark.parametrize("format", ["json", "yaml", "yaml-web"])
def test_portable_compose_literal_settings_all_formats(tmp_path, monkeypatch, format):
    import builtins
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\nMICE_PARSER_CONCURRENCY=2\n")
    desired = p.validate(VALUES, HOST)
    old_values = p.validate(VALUES | {
        "MICE_UNIFIED_ANALYSIS_ENABLED": False, "MICE_ANALYSIS_CONCURRENCY": 2,
        "MICE_PARSER_CONCURRENCY": 2, "MICE_SANDBOX_ADDRESS_LIMIT_MIB": 1024,
        "MICE_PARSER_MEMORY": 3072, "MICE_PARSER_CPUS": 2,
        "MICE_ANALYSIS_MEMORY": 1024, "MICE_ANALYSIS_CPUS": 1,
    }, HOST)
    doc = config_fixture(old_values)
    doc["name"] = "${COMPOSE_PROJECT_NAME:-mice}"
    doc["services"]["analysis"]["environment"]["MICE_PARSER_CONCURRENCY"] = "2"
    doc["services"]["analysis"]["deploy"] = {"resources": {"limits": {
        "memory": "1024m", "cpus": "1"}}}
    doc["services"]["web"]["volumes"] = ["data:/data"]
    doc["services"]["web"]["ports"] = ["0.0.0.0:8080:8000"]
    doc["volumes"] = {"data": {}}
    raw = json.dumps(doc) if format == "json" else (
        "name: " + doc["name"] + "\nservices: "
        + json.dumps(doc["services"]) + "\nvolumes: " + json.dumps(doc["volumes"]) + "\n")
    compose.write_text(raw)
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    if format == "yaml":
        pytest.importorskip("yaml")
    real_import = builtins.__import__
    def no_host_yaml(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("no host PyYAML")
        return real_import(name, *args, **kwargs)
    with patch.object(p, "web_python", return_value=json.dumps(doc)) as web:
        if format == "yaml-web":
            monkeypatch.setattr(builtins, "__import__", no_host_yaml)
        candidate_env, cfg = p.candidate(tmp_path, desired)
        if format == "yaml-web":
            web.assert_called_once()
            assert web.call_args.kwargs["input"] == raw
            assert "yaml.safe_load" in web.call_args.args[0]
        else:
            web.assert_not_called()
    assert cfg != compose
    new = json.loads(cfg.read_text())
    assert new["name"] == doc["name"]
    assert new["volumes"] == doc["volumes"]
    assert new["services"]["web"]["volumes"] == doc["services"]["web"]["volumes"]
    assert new["services"]["web"]["ports"] == doc["services"]["web"]["ports"]
    assert new["services"]["web"]["environment"] == dict(desired, SECRET="unchanged")
    assert new["services"]["analysis"]["environment"]["MICE_PARSER_CONCURRENCY"] == "5"
    assert new["services"]["analysis"]["deploy"]["resources"]["limits"] == {
        "memory": "4096m", "cpus": "5.0"}
    assert p.changed_services(doc, new, desired) == {"web", "parser", "analysis"}
    assert "MICE_PARSER_CONCURRENCY=5\n" in candidate_env.read_text()
    assert compose.read_text() == raw
    assert env.read_text() == "SECRET=keep\nMICE_PARSER_CONCURRENCY=2\n"


def test_source_yaml_with_interpolation_is_not_rewritten(tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("MICE_PARSER_CONCURRENCY=2\n")
    desired = p.validate(VALUES, HOST)
    doc = config_fixture(desired)
    for service in doc["services"].values():
        for key in service.get("environment", {}):
            if key in desired:
                service["environment"][key] = "${" + key + ":-2}"
    for name, keys in p.RESOURCE_SERVICES.items():
        if name not in doc['services']:
            continue
        for field, key in zip(("mem_limit", "cpus"), keys):
            doc["services"][name][field] = "${" + key + "}"
    raw = "# keep source comments\nservices: " + json.dumps(doc["services"]) + "\n"
    compose.write_text(raw)
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    _, cfg = p.candidate(tmp_path, desired)
    assert cfg == compose
    assert compose.read_text() == raw


@pytest.mark.parametrize("name", ["neural", "ocr-parser", "ocr-surya", "semantic", "ml", "neural-training"])
@pytest.mark.parametrize("fmt", ["json", "yaml"])
def test_extended_resource_limits_are_targeted(tmp_path, monkeypatch, name, fmt):
    memory, cpu = p.RESOURCE_SERVICES[name]
    desired = p.validate(VALUES | {memory: 5120, cpu: 4}, HOST)
    doc = config_fixture(p.validate(VALUES, HOST))
    doc["services"][name] = {"image": "mice-neural:123456789abc", "pull_policy": "never",
                             "mem_limit": "3g", "cpus": 2, "environment": {"KEEP": "yes"}}
    other = "semantic" if name != "semantic" else "ml"
    doc["services"][other] = {"mem_limit": "2g", "cpus": 1}
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\n")
    raw = json.dumps(doc) if fmt == "json" else "services: " + json.dumps(doc["services"]) + "\n"
    if fmt == "yaml":
        pytest.importorskip("yaml")
    compose.write_text(raw)
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    _, cfg = p.candidate(tmp_path, desired)
    new = json.loads(cfg.read_text())
    assert p.changed_services(doc, new, desired) == {"web", name}
    assert new["services"][name]["environment"] == {"KEEP": "yes"}
    assert new["services"][other] == doc["services"][other]
    assert p.limit_bytes(new["services"][name]["mem_limit"]) == 5120 * p.MIB
    assert float(new["services"][name]["cpus"]) == 4
    assert p.actual_matches(name, {"HostConfig": {"Memory": 5120 * p.MIB, "NanoCpus": 4 * 10**9}}, desired)
    assert compose.read_text() == raw
    assert env.read_text() == "SECRET=keep\n"


def test_extended_pairs_are_optional_but_validated():
    assert "MICE_NEURAL_CPUS" not in p.validate(VALUES, HOST)
    for extra in ({"MICE_NEURAL_CPUS": 4},
                  {"MICE_NEURAL_CPUS": 17, "MICE_NEURAL_MEMORY": 5120},
                  {"MICE_NEURAL_CPUS": True, "MICE_NEURAL_MEMORY": 5120},
                  {"MICE_NEURAL_CPUS": 4, "MICE_NEURAL_MEMORY": 40000}):
        with pytest.raises(ValueError):
            p.validate(VALUES | extra, HOST)
    assert p.validate(VALUES | {"MICE_NEURAL_MEMORY": 5120, "MICE_NEURAL_CPUS": 4}, HOST)["MICE_NEURAL_CPUS"] == "4"


@pytest.mark.parametrize("key, value, consumers", [
    ("MICE_NEURAL_CONCURRENCY", 2, {"neural"}),
    ("MICE_NEURAL_THREADS", 2, {"neural"}),
    ("MICE_NEURAL_INTEROP_THREADS", 1, {"neural"}),
    ("MICE_OCR_PARSER_CONCURRENCY", 2, {"ocr-parser"}),
    ("MICE_OCR_PARSER_CONCURRENCY", 8, {"ocr-parser"}),
    ("MICE_OCR_PARSER_CONCURRENCY", 32, {"ocr-parser"}),
    ("MICE_SURYA_CONCURRENCY", 2, {"ocr-surya"}),
    ("MICE_SURYA_GATEWAY_CONCURRENCY", 3, {"ocr-surya-gateway"}),
    ("MICE_OCR_QUEUE_SIZE", 10, {"ocr-parser", "ocr-surya"}),
    ("MICE_OCR_SLOT_WAIT_SECONDS", 30, {"ocr-parser", "ocr-surya"}),
])
def test_tuning_on_legacy_portable_compose(tmp_path, monkeypatch, key, value, consumers):
    base = p.validate(VALUES, HOST)
    doc = config_fixture(base)
    for service in p.TUNING_CONSUMERS:
        doc["services"][service] = {"image": "example:local"}
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\n")
    compose.write_text(json.dumps(doc))
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    desired = p.validate(VALUES | {key: value}, HOST)
    _, cfg = p.candidate(tmp_path, desired)
    new = json.loads(cfg.read_text())
    assert p.changed_services(doc, new, desired) == consumers | {"web"}
    for service in consumers:
        assert new["services"][service]["environment"][key] == str(value)
    for service in set(p.TUNING_CONSUMERS) - consumers:
        assert new["services"][service] == doc["services"][service]
    with pytest.raises(ValueError):
        p.validate(VALUES | {key: True}, HOST)
    with pytest.raises(ValueError):
        p.validate(VALUES | {key: p.TUNING_LIMITS[key][1] + 1}, HOST)
