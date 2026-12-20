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
