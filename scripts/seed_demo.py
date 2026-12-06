"""Seed demo tenants: 2 orgs x (3 departments + 5 users). Idempotent. Dev/test only.

Usage: `make seed`   (set SEED_PASSWORD to override the shared demo password)
Document files are ingested separately through the document upload API.
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy.ext.asyncio import AsyncEngine

from nexusai.core.config import Environment, Settings, get_settings
from nexusai.core.constants import RoleName
from nexusai.db.models.organization import Department
from nexusai.db.reference import ensure_roles
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.unscoped import OrganizationRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.services import auth as auth_service
from nexusai.services import users as user_service

DEPARTMENTS = ["HR", "Finance", "IT"]

ORGS = [
    {"name": "AcmeBank", "domain": "acmebank.example.com"},
    {"name": "TelcoCo", "domain": "telcoco.example.com"},
]

# role -> (display name, department or None)
USERS: dict[RoleName, tuple[str, str | None]] = {
    RoleName.ORG_ADMIN: ("Olivia Admin", None),
    RoleName.DEPT_ADMIN: ("Dana DeptAdmin", "IT"),
    RoleName.MANAGER: ("Marco Manager", "Finance"),
    RoleName.EMPLOYEE: ("Eli Employee", "Finance"),
    RoleName.AUDITOR: ("Aria Auditor", None),
}


async def seed(settings: Settings, password: str, engine: AsyncEngine | None = None) -> list[str]:
    if settings.app_env is Environment.PROD:
        raise SystemExit("Refusing to seed demo data when APP_ENV=prod")

    owns_engine = engine is None
    engine = engine or create_engine(settings)
    factory = create_session_factory(engine)
    lines: list[str] = []
    try:
        async with factory() as session:
            await ensure_roles(session)

        for org in ORGS:
            async with factory() as session:
                slug = org["name"].lower()
                if await OrganizationRepository(session).get_by_slug(slug):
                    lines.append(f"skip   {org['name']} (already exists)")
                    continue

                admin_email = f"{RoleName.ORG_ADMIN.value}@{org['domain']}"
                registered = await auth_service.register_organization(
                    session,
                    organization_name=org["name"],
                    email=admin_email,
                    password=password,
                    full_name=USERS[RoleName.ORG_ADMIN][0],
                )
                org_id = registered.organization.id

                dept_ids = {}
                dept_repo = DepartmentRepository(session, org_id)
                for name in DEPARTMENTS:
                    dept_ids[name] = (await dept_repo.add(Department(name=name))).id
                await session.commit()

                for role, (full_name, dept) in USERS.items():
                    if role is RoleName.ORG_ADMIN:
                        continue
                    await user_service.create_user(
                        session,
                        org_id,
                        email=f"{role.value}@{org['domain']}",
                        password=password,
                        full_name=full_name,
                        roles=[role],
                        department_id=dept_ids[dept] if dept else None,
                    )
                lines.append(
                    f"create {org['name']}: {len(DEPARTMENTS)} departments, {len(USERS)} users"
                )
    finally:
        if owns_engine:
            await engine.dispose()
    return lines


def main() -> int:
    settings = get_settings()
    password = os.getenv("SEED_PASSWORD", "ChangeMe-Demo-1!")
    for line in asyncio.run(seed(settings, password)):
        print(line)
    print(f"\nLogin as e.g. org_admin@acmebank.example.com / {password!r} (dev only)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
