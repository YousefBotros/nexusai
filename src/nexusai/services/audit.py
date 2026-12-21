"""Building audit records (P5-05).

The detail of an entry holds ids, names, counts and outcomes: never passwords, tokens, prompts,
tool arguments or document text. The audit log is readable by org admins and auditors, and a
leak through it would be a leak all the same.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from nexusai.core.logging import request_id_ctx
from nexusai.db.models.audit import AuditLog


def audit_entry(
    *,
    org_id: uuid.UUID | None,
    actor_user_id: uuid.UUID | None,
    action: str,
    resource_type: str | None = None,
    resource_id: uuid.UUID | str | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditLog:
    return AuditLog(
        org_id=org_id,
        actor_user_id=actor_user_id,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        detail=detail or {},
        request_id=request_id_ctx.get(),
        # Set here, not by the database: SQLite's now() has one-second resolution, which would
        # leave events of the same second in no particular order.
        created_at=datetime.now(UTC),
    )
