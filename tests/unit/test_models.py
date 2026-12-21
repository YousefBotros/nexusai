"""Structural guard: tenant isolation depends on every table carrying org_id."""

import nexusai.db.models  # noqa: F401
from nexusai.db.base import Base, TenantModel

# Not tenant-owned by design: the tenant itself, and global reference data.
NOT_TENANT_SCOPED = {"organizations", "roles", "permissions", "role_permissions"}


def test_every_table_has_org_id_except_allowlisted() -> None:
    for name, table in Base.metadata.tables.items():
        if name in NOT_TENANT_SCOPED:
            assert "org_id" not in table.columns, f"{name} should not be tenant-scoped"
        else:
            assert "org_id" in table.columns, f"table {name!r} is missing org_id"


def test_tenant_models_have_non_nullable_org_id() -> None:
    for model in TenantModel.__subclasses__():
        assert not model.__table__.columns["org_id"].nullable, model.__name__


def test_audit_org_id_is_the_only_nullable_org_id() -> None:
    nullable = {
        n
        for n, t in Base.metadata.tables.items()
        if "org_id" in t.columns and t.columns["org_id"].nullable
    }
    assert nullable == {"audit_logs"}
