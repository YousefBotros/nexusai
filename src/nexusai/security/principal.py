import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    """The authenticated caller. Built only from verified token claims."""

    user_id: uuid.UUID
    org_id: uuid.UUID
    email: str
    roles: frozenset[str]

    def has_any_role(self, *roles: str) -> bool:
        return bool(self.roles & set(roles))
