"""P10-02: CI and deployment workflows keep their safety properties.

actionlint checks syntax (docs/deployment.md); these check the decisions that a passing lint
would not catch.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
FILES = sorted(WORKFLOWS.glob("*.yml"))


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text())
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 reads the key `on` as True
    return data


def steps(workflow: str, job: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = load(workflow)["jobs"][job]["steps"]
    return result


def step_index(all_steps: list[dict[str, Any]], name: str) -> int:
    return next(i for i, s in enumerate(all_steps) if s.get("name") == name)


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_third_party_actions_are_pinned_to_a_commit(path: Path) -> None:
    for ref in re.findall(r"uses:\s*(\S+)", path.read_text()):
        if ref.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), ref


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_workflows_default_to_read_only_tokens(path: Path) -> None:
    assert load(path.name)["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_long_lived_cloud_credentials(path: Path) -> None:
    text = path.read_text()
    assert "credentials_json" not in text
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in text


# ---- CI -----------------------------------------------------------------------------------------
def test_ci_audits_the_locked_dependencies() -> None:
    commands = " ".join(s.get("run", "") for s in steps("ci.yml", "dependency-audit"))
    assert "uv export --frozen --no-dev" in commands
    assert "pip-audit" in commands and "--require-hashes" in commands and "--strict" in commands


def test_ci_scans_every_image_and_fails_on_fixable_high_findings() -> None:
    scan = next(s for s in steps("ci.yml", "images") if s.get("name", "").startswith("Trivy"))
    assert "for target in api worker ui mock-erp" in scan["run"]
    assert "--exit-code 1" in scan["run"] and "HIGH,CRITICAL" in scan["run"]
    trivy = load("ci.yml")["jobs"]["images"]["env"]["TRIVY_IMAGE"]
    assert re.search(r"@sha256:[0-9a-f]{64}$", trivy)


def test_ci_runs_the_production_stack_and_its_smoke_test() -> None:
    commands = " ".join(s.get("run", "") for s in steps("ci.yml", "images"))
    assert "docker-compose.prod.yml" in commands and "--wait" in commands
    assert "scripts/smoke_compose.sh" in commands


def test_ci_keeps_the_evaluation_gate() -> None:
    commands = " ".join(s.get("run", "") for s in steps("ci.yml", "checks"))
    assert "nexusai.evaluation.cli gate" in commands


# ---- deploy -------------------------------------------------------------------------------------
def test_deploying_is_off_until_the_owner_enables_it() -> None:
    jobs = load("deploy.yml")["jobs"]
    assert "vars.DEPLOY_ENABLED == 'true'" in jobs["build"]["if"]
    # Everything else waits on build, so a skipped build skips the whole deployment.
    assert jobs["staging"]["needs"] == "build"
    assert "build" in jobs["production"]["needs"]


def test_only_a_successful_ci_run_on_a_push_to_main_deploys_by_itself() -> None:
    deploy = load("deploy.yml")
    assert deploy["on"]["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    condition = deploy["jobs"]["build"]["if"]
    assert "workflow_run.conclusion == 'success'" in condition
    assert "workflow_run.event == 'push'" in condition


def test_production_comes_after_staging_with_the_same_images() -> None:
    jobs = load("deploy.yml")["jobs"]
    assert jobs["production"]["needs"] == ["build", "staging"]
    assert jobs["staging"]["with"]["environment"] == "staging"
    assert jobs["production"]["with"]["environment"] == "production"
    assert jobs["staging"]["with"]["images"] == jobs["production"]["with"]["images"]


def test_images_are_deployed_by_digest() -> None:
    push = next(s for s in steps("deploy.yml", "build") if s.get("id") == "push")
    assert '"$REGISTRY/$target@$digest"' in push["run"]


def test_the_smoke_test_drives_the_whole_user_journey_with_secret_passwords() -> None:
    smoke = next(
        s
        for s in steps("deploy-environment.yml", "deploy")
        if s.get("name") == "Smoke test the new revisions"
    )
    assert "scripts/smoke_cloud.sh run" in smoke["run"]
    for name in ("SMOKE_ADMIN_PASSWORD", "SMOKE_EMPLOYEE_PASSWORD"):
        assert smoke["env"][name] == "${{ secrets." + name + " }}"


def test_the_reduced_bootstrap_check_is_only_ever_chosen_by_hand() -> None:
    deploy = load("deploy.yml")
    assert deploy["on"]["workflow_dispatch"]["inputs"]["bootstrap"]["default"] is False
    for env in ("staging", "production"):
        assert deploy["jobs"][env]["with"]["bootstrap"] == (
            "${{ github.event_name == 'workflow_dispatch' && inputs.bootstrap }}"
        )
    called = load("deploy-environment.yml")["on"]["workflow_call"]["inputs"]["bootstrap"]
    assert called["default"] is False


def test_each_environment_job_runs_in_its_github_environment() -> None:
    """The approval and the identity binding (prod's service account can be used only from
    the `production` environment) both hang on this."""
    job = load("deploy-environment.yml")["jobs"]["deploy"]
    assert job["environment"] == "${{ inputs.environment }}"
    assert job["permissions"] == {"contents": "read", "id-token": "write"}


def test_traffic_moves_only_after_the_new_revisions_pass_the_smoke_test() -> None:
    all_steps = steps("deploy-environment.yml", "deploy")
    order = [
        step_index(all_steps, name)
        for name in [
            "Migrate",
            "New revisions, no traffic yet",
            "Smoke test the new revisions",
            "Move traffic to the new revisions",
        ]
    ]
    assert order == sorted(order)
    assert "--no-traffic" in all_steps[order[1]]["run"]


def test_ci_checks_the_terraform_without_cloud_credentials() -> None:
    job = load("ci.yml")["jobs"]["terraform"]
    commands = " ".join(s.get("run", "") for s in job["steps"])
    assert "fmt -recursive -check" in commands
    assert "init -backend=false" in commands and "-lockfile=readonly" in commands
    assert "validate" in commands and 'terraform -chdir="infra/terraform/$root" test' in commands
    assert "config" in commands and "--exit-code 1" in commands
    assert "id-token" not in str(job.get("permissions", {}))


def test_a_rerun_for_the_same_commit_reuses_its_pushed_images() -> None:
    """Review P10 F7: tags are immutable, so pushing the same commit's tag twice fails."""
    push = next(s for s in steps("deploy.yml", "build") if s.get("id") == "push")
    script = push["run"]
    assert script.index("gcloud artifacts docker images describe") < script.index("buildx build")
    assert 'if [ -z "$digest" ]' in script


def test_each_stage_has_its_own_concurrency_group() -> None:
    """Review P10 F8: a run waiting for production approval does not hold back staging."""
    deploy = load("deploy.yml")
    assert "concurrency" not in deploy
    groups = {job: spec["concurrency"]["group"] for job, spec in deploy["jobs"].items()}
    assert groups == {
        "build": "deploy-build",
        "staging": "deploy-staging",
        "production": "deploy-production",
    }
