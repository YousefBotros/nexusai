import importlib.util
from pathlib import Path

from nexusai.core.constants import PERMISSION_DESCRIPTIONS, ROLE_PERMISSIONS, Permission, RoleName

VERSIONS = Path(__file__).resolve().parents[2] / "src/nexusai/db/migrations/versions"


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seeded() -> tuple[dict[str, set[str]], dict[str, str]]:
    """The matrix and descriptions after every migration that seeds permissions."""
    base = _load("0007_permissions")
    matrix = {role: set(perms) for role, perms in base.MATRIX.items()}
    descriptions = dict(base.PERMISSIONS)
    for later in (
        "0012_llm_usage_and_the_usage_read_permission",  # usage:read (P8-02)
        "0013_failed_tasks_and_the_tasks_manage_permission",  # tasks:manage (P9-04)
    ):
        seeded = _load(later)
        for role, perms in seeded.GRANTS.items():
            matrix[role] |= set(perms)
        descriptions |= dict(seeded.PERMISSIONS)
    return matrix, descriptions


def test_the_migrations_seed_exactly_the_applications_matrix() -> None:
    seeded = {role: frozenset(perms) for role, perms in _seeded()[0].items()}

    expected = {
        role.value: frozenset(p.value for p in perms) for role, perms in ROLE_PERMISSIONS.items()
    }
    assert seeded == expected


def test_the_migrations_seed_every_permission_with_its_description() -> None:
    seeded = _seeded()[1]

    assert seeded == {p.value: d for p, d in PERMISSION_DESCRIPTIONS.items()}


def test_every_role_has_a_row_in_the_matrix() -> None:
    assert set(ROLE_PERMISSIONS) == set(RoleName)


def test_the_auditor_can_read_but_not_act() -> None:
    auditor = ROLE_PERMISSIONS[RoleName.AUDITOR]

    assert Permission.AUDIT_READ in auditor
    assert not auditor & {Permission.CHAT_USE, Permission.WORKFLOW_START, Permission.USERS_MANAGE}
