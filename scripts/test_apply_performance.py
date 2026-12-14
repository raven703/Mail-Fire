"""Host-side unit tests; no Docker daemon and no production .env."""
import json
import shlex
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
        "web": {"image": "mice-runtime:123456789abc", "environment": {**values, "SECRET": "unchanged"}},
        "parser": {"image": "mice-parser:123456789abc",
                   "environment": {"MICE_PARSER_CONCURRENCY": values["MICE_PARSER_CONCURRENCY"]},
                   "mem_limit": p.limit_bytes(values["MICE_PARSER_MEMORY"]), "cpus": float(values["MICE_PARSER_CPUS"])},
        "analysis": {"image": "mice-runtime:123456789abc",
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


def test_stage_writes_only_config_and_does_not_restart(tmp_path, monkeypatch):
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\n# retain comment\nMICE_PARSER_MEMORY=3g\n")
    compose.write_text("services:\n  parser:\n    mem_limit: ${MICE_PARSER_MEMORY:-3g}\n")
    original_compose = compose.read_bytes()
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    monkeypatch.setattr(p, "STATE", tmp_path)
    desired = p.validate(VALUES, HOST)
    oldvalues = p.validate(VALUES | {"MICE_PARSER_MEMORY": 3072, "MICE_PARSER_CONCURRENCY": 2,
        "MICE_ANALYSIS_CONCURRENCY": 2, "MICE_SANDBOX_ADDRESS_LIMIT_MIB": 1024}, HOST)
    old, new = config_fixture(oldvalues), config_fixture(desired)

    def running_row(name):
        spec = old["services"][name]
        return [{"Image": "sha256:example", "Config": {"Env": [k+"="+v for k,v in spec["environment"].items()]},
                 "HostConfig": {"Memory": spec.get("mem_limit", 0), "NanoCpus": int(spec.get("cpus", 0)*10**9)}}]

    with patch.object(p, "running", return_value=set(old["services"])), \
         patch.object(p, "base", return_value=[]), \
         patch.object(p, "config", side_effect=[old, new, new]), \
         patch.object(p, "inspect_service", side_effect=running_row), \
         patch.object(p, "run", return_value="sha256:example") as run, \
         patch.object(p, "start") as start:
        result = p.apply({}, desired, stage_only=True)
    assert result["count"] == 3
    assert "parser" in result["command"] and "analysis" in result["command"]
    assert shlex.split(result["command"])[:3] == ["--profile", "*", "up"]
    assert "--pull never" in result["command"]
    assert "SECRET=keep" in env.read_text()
    assert "# retain comment" in env.read_text()
    assert "MICE_PARSER_MEMORY='21504m'" in env.read_text()
    assert compose.read_bytes() == original_compose
    start.assert_not_called()
    assert all(call.args[:3] == ("docker", "image", "inspect") for call in run.call_args_list)


def test_portable_json_parameterizes_only_allowlisted_resources(tmp_path, monkeypatch):
    env, compose = tmp_path / ".env", tmp_path / "compose.yaml"
    env.write_text("SECRET=keep\n")
    doc = config_fixture(p.validate(VALUES, HOST))
    compose.write_text(json.dumps(doc))
    monkeypatch.setattr(p, "ENV", env)
    monkeypatch.setattr(p, "COMPOSE", compose)
    _, cfg = p.candidate(tmp_path, p.validate(VALUES, HOST))
    new = json.loads(cfg.read_text())
    assert new["services"]["parser"]["mem_limit"] == "${MICE_PARSER_MEMORY}"
    assert new["services"]["analysis"]["cpus"] == "${MICE_ANALYSIS_CPUS}"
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


def test_automatic_apply_verifies_runtime_and_preserves_order(tmp_path, monkeypatch):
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
        assert p.apply({}, values) == 1
    assert started == ["parser"]
    assert any("stop" in call.args for call in run.call_args_list)
    assert not (tmp_path / "performance-in-progress").exists()
