"""Calls to the NexusAI API on behalf of a signed-in session.

A 401 triggers one refresh with the session's refresh token, then one retry; if that fails the
session is signed out. Error bodies are reduced to the API's error code and message.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from apps.ui.sessions import Session


class SignedOut(Exception):
    """The session's tokens no longer work; the user must sign in again."""


@dataclass(frozen=True)
class ApiError(Exception):
    status: int
    code: str
    message: str


def _error(resp: httpx.Response) -> ApiError:
    try:
        body = resp.json()["error"]
        return ApiError(resp.status_code, str(body.get("code")), str(body.get("message")))
    except (ValueError, KeyError, TypeError, AttributeError):
        return ApiError(resp.status_code, "error", "The request failed.")


class ApiClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api/v1", timeout=timeout_s, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- unauthenticated ---------------------------------------------------------------------

    async def login(self, email: str, password: str) -> dict[str, Any]:
        resp = await self._http.post("/auth/token", data={"username": email, "password": password})
        if resp.status_code != 200:
            raise _error(resp)
        tokens: dict[str, Any] = resp.json()
        return tokens

    # -- authenticated -----------------------------------------------------------------------

    def _auth(self, session: Session) -> dict[str, str]:
        if session.access_token is None:
            raise SignedOut()
        return {"Authorization": f"Bearer {session.access_token}"}

    async def _refresh(self, session: Session) -> None:
        if session.refresh_token is None:
            raise SignedOut()
        resp = await self._http.post("/auth/refresh", json={"refresh_token": session.refresh_token})
        if resp.status_code != 200:
            session.access_token = session.refresh_token = None
            raise SignedOut()
        body = resp.json()
        session.access_token = body["access_token"]
        session.refresh_token = body["refresh_token"]

    async def call(self, session: Session, method: str, path: str, **kwargs: Any) -> Any:
        """JSON result of a successful call; ApiError otherwise."""
        resp = await self._http.request(method, path, headers=self._auth(session), **kwargs)
        if resp.status_code == 401:
            await self._refresh(session)
            resp = await self._http.request(method, path, headers=self._auth(session), **kwargs)
            if resp.status_code == 401:
                raise SignedOut()
        if resp.status_code >= 400:
            raise _error(resp)
        return resp.json() if resp.content else None

    @asynccontextmanager
    async def stream(
        self, session: Session, method: str, path: str, **kwargs: Any
    ) -> AsyncIterator[AsyncIterator[tuple[str, str]]]:
        """Server-sent events from the API as (event, data) pairs."""
        for attempt in (1, 2):
            request = self._http.build_request(method, path, headers=self._auth(session), **kwargs)
            resp = await self._http.send(request, stream=True)
            if resp.status_code == 401 and attempt == 1:
                await resp.aclose()
                await self._refresh(session)
                continue
            try:
                if resp.status_code == 401:
                    raise SignedOut()
                if resp.status_code >= 400:
                    await resp.aread()
                    raise _error(resp)
                yield _events(resp)
            finally:
                await resp.aclose()
            return

    async def logout(self, session: Session) -> None:
        if session.access_token is None:
            return
        body = {"refresh_token": session.refresh_token} if session.refresh_token else None
        # Signing out locally happens whatever the API says.
        with contextlib.suppress(httpx.HTTPError):
            await self._http.post("/auth/logout", headers=self._auth(session), json=body)


async def _events(resp: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    event, data = "message", list[str]()
    async for line in resp.aiter_lines():
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
