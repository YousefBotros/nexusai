"""Database error text must not reach the logs with document content in it.

create_app() reconfigures root logging (JSON to stdout), which would drop a caplog handler, so
these tests attach their own handler after the app exists and also inspect the raw stdout.
"""

import logging

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from nexusai.api.app import create_app
from nexusai.core.config import Settings

SECRET_TITLE = "CONFIDENTIAL salary bands FY2027"


class FakeDriverError(Exception):
    pass


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def captured() -> ListHandler:
    handler = ListHandler()
    logging.getLogger("nexusai.errors").addHandler(handler)
    yield handler
    logging.getLogger("nexusai.errors").removeHandler(handler)


async def test_database_error_is_logged_without_bound_parameters(
    settings: Settings, engine, captured: ListHandler, capsys: pytest.CaptureFixture[str]
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})

    @app.get("/boom-db")
    async def boom_db() -> None:
        raise IntegrityError(
            f"INSERT INTO documents (title) VALUES (?)\nDETAIL: Key (title)=({SECRET_TITLE})",
            {"title": SECRET_TITLE},
            FakeDriverError("unique violation"),
        )

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        resp = await client.get("/boom-db")

    assert resp.status_code == 500
    assert SECRET_TITLE not in resp.text
    out = capsys.readouterr()
    assert SECRET_TITLE not in out.out and SECRET_TITLE not in out.err
    record = next(r for r in captured.records if r.getMessage() == "database error")
    assert record.error_type == "IntegrityError"  # type: ignore[attr-defined]
    assert record.exc_info is None  # a traceback would repeat the bound parameters


async def test_other_unhandled_errors_keep_their_traceback(
    settings: Settings, engine, captured: ListHandler
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("programming error")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        await client.get("/boom")

    record = next(r for r in captured.records if r.getMessage() == "unhandled exception")
    assert record.exc_info is not None
