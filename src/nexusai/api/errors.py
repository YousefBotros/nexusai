import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from nexusai.api.middleware.request_context import REQUEST_ID_HEADER
from nexusai.core.exceptions import AppError
from nexusai.core.logging import restored_log_context
from nexusai.ingestion.errors import ParseError

PARSE_ERROR_STATUS: dict[str, int] = {
    "unsupported_format": 415,
    "file_too_large": 413,
    "invalid_filename": 422,
    "archive_limit_exceeded": 422,
    "malformed_document": 422,
    "encrypted_document": 422,
    "decoding_failed": 422,
    "empty_document": 422,
}


def _first_line(exc: BaseException) -> str:
    """SQLAlchemy appends the SQL text and bound parameters after the first line. Those can hold
    document titles or other content, so only the first line is ever logged."""
    text = str(exc)
    return text.splitlines()[0][:300] if text else ""


def log_unhandled(exc: BaseException) -> None:
    with restored_log_context(exc):  # the request's ids, though its middleware has finished
        if isinstance(exc, SQLAlchemyError):
            logger.error(
                "database error",
                extra={"error_type": type(exc).__name__, "error_detail": _first_line(exc)},
            )
        else:
            logger.error("unhandled exception", exc_info=exc)


logger = logging.getLogger("nexusai.errors")


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    *,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": {"code": code, "message": message, "request_id": _request_id(request)}
    }
    if details is not None:
        body["error"]["details"] = details
    out_headers = dict(headers or {})
    if (rid := _request_id(request)) is not None:
        out_headers.setdefault(REQUEST_ID_HEADER, rid)
    return JSONResponse(body, status_code=status_code, headers=out_headers)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error("application error", exc_info=exc)
        return error_response(
            request,
            exc.status_code,
            exc.code,
            exc.message,
            details=exc.details,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": [str(p) for p in e["loc"]], "msg": e["msg"], "type": e["type"]}
            for e in exc.errors()
        ]
        return error_response(
            request, 422, "validation_error", "Request validation failed", details=details
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large"}.get(
            exc.status_code, "http_error"
        )
        headers = dict(exc.headers) if exc.headers else None
        return error_response(request, exc.status_code, code, str(exc.detail), headers=headers)

    @app.exception_handler(ParseError)
    async def _parse_error(request: Request, exc: ParseError) -> JSONResponse:
        status = PARSE_ERROR_STATUS.get(exc.code, 422)
        return error_response(request, status, exc.code, exc.message)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log_unhandled(exc)
        return error_response(request, 500, "internal_error", "Internal server error")
