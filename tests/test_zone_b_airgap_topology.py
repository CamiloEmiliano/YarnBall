"""Automated Zone B Docker Compose air-gap & env-isolation invariants (ADR-00053 Stage 5b-3)."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"


def _load_compose() -> Dict[str, Any]:
    data = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "Expected mapping in docker-compose.yml"
    return data


def _extract_env_file_paths(svc_cfg: Dict[str, Any]) -> List[str]:
    raw = svc_cfg.get("env_file")
    if not raw:
        return []
    entries = raw if isinstance(raw, list) else [raw]
    paths: List[str] = []
    for entry in entries:
        if isinstance(entry, str):
            paths.append(entry.strip())
        elif isinstance(entry, dict) and "path" in entry:
            paths.append(str(entry["path"]).strip())
    return paths


def test_compose_defines_internal_net_core_and_external_net_egress() -> None:
    """ADR-00053 §4.4: Define external `net_egress` and strictly internal `net_core`."""
    compose = _load_compose()
    networks = compose.get("networks", {})
    assert isinstance(networks, dict)
    assert "net_core" in networks
    assert "net_egress" in networks
    assert networks["net_core"].get("internal") is True
    assert networks["net_egress"].get("internal") is not True


def test_only_kafka_is_dual_homed_and_zone_b_services_stay_on_net_core() -> None:
    """Legacy `finnhub_scheduler` is removed; ONLY `kafka` bridges `net_egress` and `net_core`."""
    compose = _load_compose()
    services: Dict[str, Any] = compose["services"]

    assert "finnhub_scheduler" not in services
    assert set(services["kafka"].get("networks", [])) == {"net_egress", "net_core"}

    expected_zone_b = (
        "memgraph",
        "memgraph_lab",
        "postgres",
        "db_init",
        "memgraph_hydrator",
        "stream_consumer",
        "memgraph_consumer",
        "retriever",
        "ollama",
    )
    for svc_name in expected_zone_b:
        assert svc_name in services, f"Expected Zone B service {svc_name!r} in docker-compose.yml"
        assert set(services[svc_name].get("networks", [])) == {"net_core"}, (
            f"Service {svc_name!r} must attach strictly to net_core"
        )


def test_all_host_ports_bind_strictly_to_loopback() -> None:
    """ADR-00053 §4.4: All published host ports MUST bind explicitly to `127.0.0.1:`."""
    compose = _load_compose()
    services: Dict[str, Any] = compose["services"]
    published_count = 0
    for svc_name, svc_cfg in services.items():
        for binding in svc_cfg.get("ports", []):
            text = str(binding).strip()
            assert text.startswith("127.0.0.1:"), (
                f"Service {svc_name!r} exposes non-loopback port binding: {text!r}"
            )
            published_count += 1
    assert published_count == 5


def test_zone_b_services_use_env_core_only_never_monolithic_env_or_ingest() -> None:
    """Zone B services use `.env.core` only and NEVER mount monolithic `.env` or `.env.ingest`."""
    compose = _load_compose()
    services: Dict[str, Any] = compose["services"]

    for svc_name, svc_cfg in services.items():
        env_paths = _extract_env_file_paths(svc_cfg)
        for path in env_paths:
            assert path != ".env", f"Service {svc_name!r} still references monolithic '.env'"
            assert ".env.ingest" not in path, f"Zone B service {svc_name!r} must never mount '.env.ingest'"

    for core_svc in (
        "memgraph",
        "postgres",
        "db_init",
        "memgraph_hydrator",
        "stream_consumer",
        "memgraph_consumer",
        "retriever",
    ):
        assert ".env.core" in _extract_env_file_paths(services[core_svc]), (
            f"Zone B service {core_svc!r} must load '.env.core'"
        )


def test_zone_b_inference_and_consumers_enforce_hf_offline_and_ro_diode_mounts() -> None:
    """Zone B Python runtimes enforce HuggingFace offline env vars and `:ro` diode mounts."""
    compose = _load_compose()
    services: Dict[str, Any] = compose["services"]

    for py_svc in (
        "db_init",
        "memgraph_hydrator",
        "stream_consumer",
        "memgraph_consumer",
        "retriever",
    ):
        env_map = services[py_svc].get("environment", {})
        assert env_map.get("HF_HUB_OFFLINE") == "1"
        assert env_map.get("TRANSFORMERS_OFFLINE") == "1"
        assert env_map.get("HF_HUB_DISABLE_TELEMETRY") == "1"

    for diode_svc in ("stream_consumer", "memgraph_consumer", "retriever"):
        volumes = [str(v) for v in services[diode_svc].get("volumes", [])]
        assert any(v.endswith("/staging_drop:ro") for v in volumes), (
            f"Service {diode_svc!r} must mount staging_drop read-only (:ro)"
        )
        assert any(v.endswith("/models_cache:ro") for v in volumes), (
            f"Service {diode_svc!r} must mount models_cache read-only (:ro)"
        )


def test_airgap_ollama_profile_is_opt_in_and_internal_only() -> None:
    """Opt-in air-gap Ollama sits strictly on `net_core` with zero host ports."""
    compose = _load_compose()
    ollama_cfg = compose["services"]["ollama"]
    assert ollama_cfg.get("profiles") == ["airgap-ollama"]
    assert ollama_cfg.get("networks") == ["net_core"]
    assert not ollama_cfg.get("ports"), "Air-gap Ollama must not expose host ports"
    assert "ollama_models" in compose.get("volumes", {})


def test_docker_compose_config_syntax_if_docker_available() -> None:
    """Validate rendered Compose schema via `docker compose config -q` when Docker CLI is present."""
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        pytest.skip("docker CLI not installed in test environment")

    for cmd in (
        [docker_bin, "compose", "-f", str(COMPOSE_PATH), "config", "-q"],
        [docker_bin, "compose", "-f", str(COMPOSE_PATH), "--profile", "airgap-ollama", "config", "-q"],
    ):
        proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Compose validation failed ({cmd}): {proc.stderr}"
