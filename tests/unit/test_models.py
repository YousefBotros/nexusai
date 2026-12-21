"""Structural guard: tenant isolation depends on every table carrying org_id."""

import nexusai.db.models  # noqa: F401
from nexusai.db.base import Base, TenantModel

# Not tenant-owned by design: the tenant itself, and global reference data.
# Evaluation runs are platform data: they span organizations and hold golden item ids and scores,
# never a tenant's records (db/models/evaluation.py, AMD-046).
NOT_TENANT_SCOPED = {
    "organizations",
    "roles",
    "permissions",
    "role_permissions",
    "eval_runs",
    "eval_results",
}
# Nullable org_id like audit_logs: some events have no known tenant.
NULLABLE_ORG_ID = {"audit_logs", "security_events"}


def test_every_table_has_org_id_except_allowlisted() -> None:
    for name, table in Base.metadata.tables.items():
        if name in NOT_TENANT_SCOPED:
            assert "org_id" not in table.columns, f"{name} should not be tenant-scoped"
        else:
            assert "org_id" in table.columns, f"table {name!r} is missing org_id"


def test_tenant_models_have_non_nullable_org_id() -> None:
    for model in TenantModel.__subclasses__():
        assert not model.__table__.columns["org_id"].nullable, model.__name__


def test_only_the_append_only_logs_have_a_nullable_org_id() -> None:
    nullable = {
        n
        for n, t in Base.metadata.tables.items()
        if "org_id" in t.columns and t.columns["org_id"].nullable
    }
    assert nullable == NULLABLE_ORG_ID
