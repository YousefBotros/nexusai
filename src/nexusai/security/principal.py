import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    """The authenticated caller.

    Identity (user and org) comes from a verified token; roles and permissions are re-read from
    PostgreSQL on every request (P5-01, P5-02), so they are never older than the request.
    """

    user_id: uuid.UUID
    org_id: uuid.UUID
    email: str
    roles: frozenset[str]
    permissions: frozenset[str] = frozenset()

    def can(self, permission: str) -> bool:
        return permission in self.permissions
