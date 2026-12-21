import importlib.util
from pathlib import Path

from nexusai.core.constants import PERMISSION_DESCRIPTIONS, ROLE_PERMISSIONS, Permission, RoleName

MIGRATION = (
    Path(__file__).resolve().parents[2] / "src/nexusai/db/migrations/versions/0007_permissions.py"
)


def _migration():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("migration_0007", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_seeds_exactly_the_applications_matrix() -> None:
    seeded = {role: frozenset(perms) for role, perms in _migration().MATRIX.items()}

    expected = {
        role.value: frozenset(p.value for p in perms) for role, perms in ROLE_PERMISSIONS.items()
    }
    assert seeded == expected


def test_the_migration_seeds_every_permission_with_its_description() -> None:
    seeded = dict(_migration().PERMISSIONS)

    assert seeded == {p.value: d for p, d in PERMISSION_DESCRIPTIONS.items()}


def test_every_role_has_a_row_in_the_matrix() -> None:
    assert set(ROLE_PERMISSIONS) == set(RoleName)


def test_the_auditor_can_read_but_not_act() -> None:
    auditor = ROLE_PERMISSIONS[RoleName.AUDITOR]

    assert Permission.AUDIT_READ in auditor
    assert not auditor & {Permission.CHAT_USE, Permission.WORKFLOW_START, Permission.USERS_MANAGE}
