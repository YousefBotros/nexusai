import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    """The authenticated caller.

    Identity (user and org) comes from a verified token; roles are re-read from PostgreSQL on
    every request (P5-01), so they are never older than the request.
    """

    user_id: uuid.UUID
    org_id: uuid.UUID
    email: str
    roles: frozenset[str]

    def has_any_role(self, *roles: str) -> bool:
        return bool(self.roles & set(roles))
