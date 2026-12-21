"""GET /metrics in the Prometheus text format (P8-03).

Outside `/api/v1`: it is for the scraper, not for users, and it carries no tenant data (labels are
bounded; see `observability.metrics`). With `METRICS_TOKEN` set, a scrape must send it as a bearer
token. Without one, keep the endpoint on the internal network (compose does not publish it beyond
the API port).
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from nexusai.core.exceptions import NotFoundError

router = APIRouter(tags=["health"])


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    token: str = request.app.state.settings.metrics_token
    if token:
        sent = request.headers.get("Authorization", "")
        if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
            raise NotFoundError("Not found")  # do not confirm that the endpoint exists
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
