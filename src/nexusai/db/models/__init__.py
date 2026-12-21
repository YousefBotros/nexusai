"""Import every model so `Base.metadata` is complete (needed by Alembic)."""

from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.agent import Approval, WorkflowRun, WorkflowStep
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.auth import RefreshToken
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.models.document import (
    Document,
    DocumentSupersession,
    DocumentVersion,
    IngestionJob,
)
from nexusai.db.models.evaluation import EvalResult, EvalRun
from nexusai.db.models.failed_task import FailedTask
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.security import SecurityEvent
from nexusai.db.models.usage import LlmUsage
from nexusai.db.models.user import Permission, Role, RolePermission, User, UserRole

__all__ = [
    "Approval",
    "AuditLog",
    "Conversation",
    "Department",
    "Document",
    "DocumentAcl",
    "DocumentSupersession",
    "DocumentVersion",
    "EvalResult",
    "EvalRun",
    "FailedTask",
    "IngestionJob",
    "LlmUsage",
    "Message",
    "Organization",
    "Permission",
    "RefreshToken",
    "ReimbursementRequest",
    "Role",
    "RolePermission",
    "SecurityEvent",
    "User",
    "UserRole",
    "WorkflowRun",
    "WorkflowStep",
]
