"""P10-01: the images and the production Compose file keep their security properties.

Checked statically, without Docker; the full stack was also run (README, "Production images").
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "infra/docker/Dockerfile").read_text()
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())
SERVICES: dict[str, Any] = COMPOSE["services"]
TARGETS = ["api", "worker", "ui", "mock-erp"]
APP_SERVICES = ["migrate", "api", "worker", "ui", "mock-erp"]
STORES = ["postgres", "redis", "qdrant"]
SECRETS = ["POSTGRES_PASSWORD", "REDIS_PASSWORD", "QDRANT_API_KEY", "ERP_API_KEY"]


def stage(name: str) -> str:
    """The text of one Dockerfile stage, up to the next FROM."""
    match = re.search(
        rf"^FROM \S+ AS {re.escape(name)}\n(.*?)(?=^FROM |\Z)", DOCKERFILE, re.M | re.S
    )
    assert match, f"no stage {name}"
    return match.group(1)


# ---- images -------------------------------------------------------------------------------------
@pytest.mark.parametrize("target", TARGETS)
def test_every_target_builds_on_the_shared_runtime(target: str) -> None:
    assert re.search(rf"^FROM runtime AS {re.escape(target)}$", DOCKERFILE, re.M)


@pytest.mark.parametrize("target", TARGETS)
def test_every_target_has_a_health_check_and_a_command(target: str) -> None:
    body = stage(target)
    assert "HEALTHCHECK" in body
    assert "\nCMD " in body


def test_the_runtime_runs_as_an_unprivileged_user() -> None:
    users = re.findall(r"^USER (\S+)", DOCKERFILE, re.M)
    assert users == ["10001:10001"]  # set once, in runtime; no target switches back to root
    assert "USER" in stage("runtime")


def test_base_images_are_pinned_to_exact_versions() -> None:
    for image in re.findall(r"^ARG \w+_IMAGE=(\S+)", DOCKERFILE, re.M):
        assert re.search(r":\d+\.\d+\.\d+", image), image


def test_dependencies_come_from_the_lockfile() -> None:
    assert DOCKERFILE.count("uv sync --frozen --no-dev") == 2


def test_the_build_context_is_an_allowlist() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines[0] == "*"
    included = {line[1:].rstrip("/") for line in lines if line.startswith("!")}
    assert not included & {".env", ".env.prod", "data", "storage", ".venv", ".git", "eval"}


# ---- production Compose -------------------------------------------------------------------------
@pytest.mark.parametrize("service", APP_SERVICES)
def test_application_containers_are_hardened(service: str) -> None:
    spec = SERVICES[service]
    assert spec["read_only"] is True
    assert spec["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in spec["security_opt"]


@pytest.mark.parametrize("store", STORES)
def test_the_data_stores_are_internal_only(store: str) -> None:
    assert "ports" not in SERVICES[store]
    assert SERVICES[store]["networks"] == ["stores"]
    assert COMPOSE["networks"]["stores"]["internal"] is True


@pytest.mark.parametrize("service", ["api", "ui"])
def test_published_ports_are_bound_to_loopback(service: str) -> None:
    for port in SERVICES[service]["ports"]:
        assert port.startswith("127.0.0.1:"), port


def test_the_api_and_worker_start_only_after_a_successful_migration() -> None:
    for service in ["api", "worker"]:
        assert SERVICES[service]["depends_on"]["migrate"] == {
            "condition": "service_completed_successfully"
        }
    assert SERVICES["migrate"]["command"] == ["alembic", "upgrade", "head"]


def test_the_api_and_worker_share_the_upload_store() -> None:
    assert "uploads:/data/storage" in SERVICES["api"]["volumes"]
    assert "uploads:/data/storage" in SERVICES["worker"]["volumes"]


def test_exactly_one_worker_runs_the_periodic_dispatcher() -> None:
    beats = [
        name for name, spec in SERVICES.items() if spec.get("environment", {}).get("WORKER_BEAT")
    ]
    assert beats == ["worker"]


def test_no_secret_has_a_value_in_the_file() -> None:
    """Every secret is interpolated as required (`${NAME:?...}`): never a literal, never a
    silent default."""
    text = (ROOT / "docker-compose.prod.yml").read_text()
    for name in SECRETS:
        assert re.search(rf"\$\{{{name}:\?", text), name
        assert not re.search(rf"\$\{{{name}:-", text), name
    assert "JWT_SECRET_KEY" not in text  # only from .env.prod


def test_the_example_env_file_has_no_values_for_secrets() -> None:
    example = (ROOT / ".env.prod.example").read_text()
    for name in [*SECRETS, "JWT_SECRET_KEY", "GEMINI_API_KEY", "JINA_API_KEY"]:
        assert re.search(rf"^{name}=$", example, re.M), name


def test_the_runtime_drops_the_base_images_packaging_tools() -> None:
    """Never used at run time, and their vendored copies carried HIGH CVEs (P10-02)."""
    assert "pip uninstall --yes --quiet pip setuptools wheel" in stage("runtime")


def test_the_state_vm_writes_its_config_before_starting_containers_on_every_boot() -> None:
    """Review P10 F4: a container started by Docker at boot, before the script, would make
    Docker create the missing config file's path as a directory, and Redis would stay down."""
    script = (ROOT / "infra/terraform/environment/state-cloud-init.yaml").read_text()
    runs = [line for line in script.splitlines() if "docker run" in line]
    assert runs and all("--restart on-failure" in line for line in runs)
    order = [
        script.index("docker rm -f redis qdrant"),
        script.index("rm -rf /run/nexusai"),
        script.index("> /run/nexusai/redis.conf"),
        script.index("docker run -d --name redis"),
    ]
    assert order == sorted(order)


@pytest.mark.parametrize("service", ["ui", "mock-erp"])
def test_the_ui_and_mock_erp_get_no_backend_secrets(service: str) -> None:
    """Review P10 F10: they need none, and a compromised UI with JWT_SECRET_KEY could forge
    API tokens."""
    spec = SERVICES[service]
    assert "env_file" not in spec
    assert not any(name in spec.get("environment", {}) for name in [*SECRETS, "JWT_SECRET_KEY"])
