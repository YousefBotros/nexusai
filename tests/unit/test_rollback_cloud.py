"""P10-05: the one-command rollback, run against a fake `gcloud` that records its calls.

Checks what it changes, in which order, and above all that a rollback which cannot complete
changes nothing.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/rollback_cloud.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"
TAG = "sha-0123456"

FAKE_GCLOUD = """#!/usr/bin/env bash
echo "$*" >> "$GCLOUD_LOG"
case "$*" in
  *"services describe"*"metadata.name"*)
    for missing in $FAKE_MISSING; do
      case "$*" in *"nexusai-$missing-"*) exit 1 ;; esac
    done
    echo present ;;
  *"services describe"*"status.traffic"*) echo "$FAKE_TAGS" ;;
  *"artifacts docker images describe"*) [ -z "$FAKE_NO_IMAGE" ] || exit 1; echo sha256:abc ;;
esac
"""


def rollback(
    tmp_path: Path, *args: str, tags: str, missing: str = "", no_image: bool = False
) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(FAKE_GCLOUD)
    gcloud.chmod(0o755)
    log = tmp_path / "gcloud.log"
    log.write_text("")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GCLOUD_LOG": str(log),
        "FAKE_TAGS": tags,
        "FAKE_MISSING": missing,
        "FAKE_NO_IMAGE": "1" if no_image else "",
        "GCP_PROJECT_ID": "proj",
        "GCP_REGION": "us-central1",
    }
    done = subprocess.run(  # noqa: S603 - our own script, fixed arguments
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False
    )
    return done.returncode, log.read_text().splitlines()


def changes(calls: list[str]) -> list[str]:
    return [c for c in calls if "update-traffic" in c or "worker-pools deploy" in c]


def test_every_service_moves_to_the_release_and_the_worker_gets_its_image(
    tmp_path: Path,
) -> None:
    code, calls = rollback(tmp_path, "prod", SHA, tags=f"sha-fedcba9;{TAG}")

    assert code == 0
    moved = [shlex.split(c)[3] for c in changes(calls) if "update-traffic" in c]
    assert moved == ["nexusai-api-prod", "nexusai-ui-prod", "nexusai-mock-erp-prod"]
    assert all(f"--to-tags {TAG}=100" in c for c in changes(calls) if "update-traffic" in c)
    assert changes(calls)[-1].endswith(
        f"--image us-central1-docker.pkg.dev/proj/nexusai/worker:{SHA} --quiet"
    )


def test_a_release_that_is_not_deployed_changes_nothing(tmp_path: Path) -> None:
    code, calls = rollback(tmp_path, "prod", SHA, tags="sha-fedcba9")

    assert code == 1
    assert changes(calls) == []


@pytest.mark.parametrize("args", [("prod", "0123456"), ("prod", "HEAD"), ("dev", SHA), ("prod",)])
def test_bad_arguments_change_nothing(tmp_path: Path, args: tuple[str, ...]) -> None:
    code, calls = rollback(tmp_path, *args, tags=TAG)

    assert code == 2
    assert changes(calls) == []


def test_an_environment_without_the_mock_erp_rolls_back_the_rest(tmp_path: Path) -> None:
    code, calls = rollback(tmp_path, "staging", SHA, tags=TAG, missing="mock-erp")

    assert code == 0
    assert not any("mock-erp" in c for c in changes(calls))
    assert any("nexusai-api-staging" in c for c in changes(calls))


def test_list_shows_the_deployed_releases_and_changes_nothing(tmp_path: Path) -> None:
    code, calls = rollback(tmp_path, "prod", "--list", tags=f"sha-fedcba9;{TAG}")

    assert code == 0
    assert changes(calls) == []


def test_a_release_whose_worker_image_was_cleaned_up_changes_nothing(tmp_path: Path) -> None:
    """Review P10 F9: the registry keeps 10 versions; past that, stop before moving traffic."""
    code, calls = rollback(tmp_path, "prod", SHA, tags=TAG, no_image=True)

    assert code == 1
    assert changes(calls) == []
