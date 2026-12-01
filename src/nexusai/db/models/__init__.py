"""Import every model so `Base.metadata` is complete (needed by Alembic)."""

from nexusai.db.models.audit import AuditLog
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.models.document import Document
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import Role, User, UserRole

__all__ = [
    "AuditLog",
    "Conversation",
    "Department",
    "Document",
    "Message",
    "Organization",
    "Role",
    "User",
    "UserRole",
]
