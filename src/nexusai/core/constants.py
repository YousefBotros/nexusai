from enum import StrEnum


class RoleName(StrEnum):
    EMPLOYEE = "employee"
    MANAGER = "manager"
    DEPT_ADMIN = "dept_admin"
    ORG_ADMIN = "org_admin"
    AUDITOR = "auditor"


ROLE_DESCRIPTIONS: dict[RoleName, str] = {
    RoleName.EMPLOYEE: "Regular employee",
    RoleName.MANAGER: "Team manager; can approve workflow requests",
    RoleName.DEPT_ADMIN: "Department administrator",
    RoleName.ORG_ADMIN: "Organization administrator",
    RoleName.AUDITOR: "Read-only access to audit data",
}


class Permission(StrEnum):
    """What a role may do (P5-02, Appendix A). Roles still decide breadth: a department admin's
    `documents:write` covers their own department, an org admin's the whole organization."""

    DOCUMENTS_READ = "documents:read"
    DOCUMENTS_WRITE = "documents:write"
    DOCUMENTS_CLASSIFY = "documents:classify"
    CHAT_USE = "chat:use"
    WORKFLOW_START = "workflow:start"
    WORKFLOW_APPROVE = "workflow:approve"
    USERS_READ = "users:read"
    USERS_MANAGE = "users:manage"
    AUDIT_READ = "audit:read"
    EVAL_RUN = "eval:run"
    USAGE_READ = "usage:read"
    TASKS_MANAGE = "tasks:manage"


PERMISSION_DESCRIPTIONS: dict[Permission, str] = {
    Permission.DOCUMENTS_READ: "Read document content the access rules allow (answers, search)",
    Permission.DOCUMENTS_WRITE: "Upload documents and versions; list and read document metadata",
    Permission.DOCUMENTS_CLASSIFY: "Change a document's access level and lifecycle",
    Permission.CHAT_USE: "Ask questions and keep conversations",
    Permission.WORKFLOW_START: "Start agent runs and workflows",
    Permission.WORKFLOW_APPROVE: "Approve or reject paused workflow steps",
    Permission.USERS_READ: "List users of the organization",
    Permission.USERS_MANAGE: "Create users and assign roles",
    Permission.AUDIT_READ: "Read the audit log and security events",
    Permission.EVAL_RUN: "Run evaluations",
    Permission.USAGE_READ: "Read provider usage and cost",
    Permission.TASKS_MANAGE: "List and replay background tasks that used up their retries",
}

_MEMBER = frozenset(
    {
        Permission.DOCUMENTS_READ,
        Permission.CHAT_USE,
        Permission.WORKFLOW_START,
    }
)

# The application's copy of the matrix. Migration 0007 seeds a literal copy; a test keeps them
# equal.
ROLE_PERMISSIONS: dict[RoleName, frozenset[Permission]] = {
    RoleName.EMPLOYEE: _MEMBER,
    RoleName.MANAGER: _MEMBER | {Permission.WORKFLOW_APPROVE},
    RoleName.DEPT_ADMIN: _MEMBER | {Permission.WORKFLOW_APPROVE, Permission.DOCUMENTS_WRITE},
    RoleName.ORG_ADMIN: frozenset(Permission),
    RoleName.AUDITOR: frozenset(
        {Permission.DOCUMENTS_READ, Permission.USERS_READ, Permission.AUDIT_READ}
    ),
}

API_V1_PREFIX = "/api/v1"


class Classification(StrEnum):
    PUBLIC = "PUBLIC"
    INTERNAL = "INTERNAL"
    CONFIDENTIAL = "CONFIDENTIAL"
    RESTRICTED = "RESTRICTED"


class AccessLevel(StrEnum):
    """Who may read a document's content. NEEDS_REVIEW is a hard gate: no grant overrides it."""

    ALL_EMPLOYEES = "ALL_EMPLOYEES"  # every active member of the same organization
    PUBLIC = "PUBLIC"  # same as ALL_EMPLOYEES: scoped to the organization, never global
    ROLE_RESTRICTED = "ROLE_RESTRICTED"  # explicit grants required
    NAMED_RESTRICTED = "NAMED_RESTRICTED"  # explicit grants required
    NEEDS_REVIEW = "NEEDS_REVIEW"  # inaccessible until the classification is resolved


class LifecycleStatus(StrEnum):
    """Document lifecycle from the manifest. Separate from ingestion status."""

    CURRENT = "CURRENT"
    UNDETERMINED = "UNDETERMINED"
    SUPERSEDED = "SUPERSEDED"
    DRAFT = "DRAFT"


class IngestionStatus(StrEnum):
    """Processing state of one ingestion version. Separate from lifecycle."""

    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    READY = "READY"
    FAILED = "FAILED"
    RETIRED = "RETIRED"


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class SupersessionStatus(StrEnum):
    PROPOSED = "PROPOSED"
    CONFIRMED = "CONFIRMED"


class GrantScope(StrEnum):
    """DEPARTMENT: a role grant applies only inside the document's department.
    ORGANIZATION: a role grant applies across departments (explicit only, never inferred)."""

    DEPARTMENT = "DEPARTMENT"
    ORGANIZATION = "ORGANIZATION"


class FileType(StrEnum):
    PDF = "PDF"
    DOCX = "DOCX"
    TXT = "TXT"
    CSV = "CSV"
