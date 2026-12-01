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
