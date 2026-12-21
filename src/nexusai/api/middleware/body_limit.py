"""A size cap on request bodies outside the upload routes (P5-08).

Without it a JSON endpoint reads the whole body into memory before Pydantic's field limits can
reject it, so one large request can exhaust a worker. The cap is applied while the body is read,
which also covers clients that send no Content-Length. Uploads keep their own, larger limit.

The overflow is raised as an HTTPException from inside the body read: FastAPI re-raises those
unchanged, so the app's error handler answers with the usual envelope.
"""

import re

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nexusai.core.constants import API_V1_PREFIX

UPLOAD_PATHS = re.compile(
    rf"^{re.escape(API_V1_PREFIX)}"
    r"(?:/documents(?:/[^/]+/versions)?|/agent/runs/with-receipt)/?$"
)


def _too_large(max_bytes: int) -> HTTPException:
    return HTTPException(status_code=413, detail=f"Request body exceeds {max_bytes} bytes")


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or UPLOAD_PATHS.match(scope["path"]):
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length")
        declared_too_large = (
            declared is not None and declared.isdigit() and (int(declared) > self.max_bytes)
        )
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            if declared_too_large:
                raise _too_large(self.max_bytes)
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _too_large(self.max_bytes)
            return message

        await self.app(scope, limited_receive, send)
