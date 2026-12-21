"""Seed a scratch database for the load test (P7-07).

    DATABASE_URL=postgresql+asyncpg://.../nexusai_load python -m tests.load.seed --employees 60

Creates AcmeBank (its slug selects the real expense policy) with a Finance department, one
approver (manager + department admin, who also uploads), the employees and 20 readable
documents with a current version, as ingestion would leave them. Refuses a database that already
has organizations, so it can never write into a real one.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys

from sqlalchemy import func, select

from nexusai.core.config import get_settings
from nexusai.core.constants import AccessLevel, LifecycleStatus, RoleName
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.models.organization import Department, Organization
from nexusai.db.reference import ensure_roles
from nexusai.db.session import create_engine, create_session_factory
from nexusai.services.users import stage_user

PASSWORD = "load-test-password-1"  # scratch database only
DOMAIN = "acmebank.load.invalid"
DOCUMENTS = 20


def employee_email(i: int) -> str:
    return f"employee-{i:03d}@{DOMAIN}"


APPROVER_EMAIL = f"approver@{DOMAIN}"


async def seed(employees: int) -> None:
    engine = create_engine(get_settings())
    sessions = create_session_factory(engine)
    try:
        async with sessions() as s:
            if await s.scalar(select(func.count()).select_from(Organization)):
                sys.exit("refusing: this database already has organizations")
            await ensure_roles(s)
            org = Organization(name="AcmeBank", slug="acmebank")
            s.add(org)
            await s.flush()
            finance = Department(org_id=org.id, name="Finance")
            s.add(finance)
            await s.flush()
            await stage_user(
                s,
                org.id,
                email=APPROVER_EMAIL,
                password=PASSWORD,
                full_name="Load approver",
                roles=[RoleName.MANAGER, RoleName.DEPT_ADMIN],
                department_id=finance.id,
            )
            for i in range(employees):
                await stage_user(
                    s,
                    org.id,
                    email=employee_email(i),
                    password=PASSWORD,
                    full_name=f"Load employee {i}",
                    roles=[RoleName.EMPLOYEE],
                    department_id=finance.id,
                )
            for i in range(DOCUMENTS):
                doc = Document(
                    org_id=org.id,
                    department_id=finance.id,
                    external_id=f"LOAD-{i:03d}",
                    title=f"Load policy {i}",
                    document_type="policy",
                    classification="INTERNAL",
                    access_level=AccessLevel.ALL_EMPLOYEES.value,
                    lifecycle_status=LifecycleStatus.CURRENT.value,
                    manifest_snapshot={},
                )
                s.add(doc)
                await s.flush()
                s.add(
                    DocumentVersion(
                        org_id=org.id,
                        document_id=doc.id,
                        version_number=1,
                        ingestion_status="READY",
                        is_current=True,
                        filename=f"load-{i:03d}.pdf",
                        file_type="PDF",
                        size_bytes=1,
                        content_sha256=hashlib.sha256(f"load-{i}".encode()).hexdigest(),
                    )
                )
            await s.commit()
    finally:
        await engine.dispose()
    print(f"seeded AcmeBank: {employees} employees, 1 approver, {DOCUMENTS} documents")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--employees", type=int, default=60)
    asyncio.run(seed(parser.parse_args().employees))


if __name__ == "__main__":
    main()
