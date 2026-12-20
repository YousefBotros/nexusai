"""A Qdrant HTTP client that can only read.

Every request is checked against an explicit allowlist of method and path before it is sent.
Anything else raises ReadOnlyViolation without touching the network. The allowlist is deliberately
short and contains no endpoint that creates, deletes, updates, snapshots, or changes aliases.

Read-only POST endpoints (count) are allowed because the request body carries a filter only.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

COLLECTION = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")

# (method, compiled path pattern). Order does not matter; a request must match one entry exactly.
ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/$")),
    ("GET", re.compile(r"^/readyz$")),
    ("GET", re.compile(r"^/collections$")),
    ("GET", re.compile(r"^/collections/[A-Za-z0-9_\-]{1,128}$")),
    ("GET", re.compile(r"^/collections/[A-Za-z0-9_\-]{1,128}/aliases$")),
    ("GET", re.compile(r"^/collections/[A-Za-z0-9_\-]{1,128}/snapshots$")),
    ("GET", re.compile(r"^/aliases$")),
    ("POST", re.compile(r"^/collections/[A-Za-z0-9_\-]{1,128}/points/count$")),
)


class ReadOnlyViolation(RuntimeError):
    """A request outside the read-only allowlist was attempted. Nothing was sent."""


class QdrantUnavailable(RuntimeError):
    """The server could not be reached or returned an unusable response."""


def is_allowed(method: str, path: str) -> bool:
    return any(method == allowed and pattern.match(path) for allowed, pattern in ALLOWED)


class ReadOnlyQdrant:
    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout_s: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._headers = {"api-key": api_key} if api_key else {}
        self._client = httpx.Client(timeout=timeout_s, transport=transport)

    def close(self) -> None:
        self._client.close()

    def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if not is_allowed(method, path):
            raise ReadOnlyViolation(f"{method} {path} is not a read-only endpoint")
        try:
            response = self._client.request(
                method, f"{self._base}{path}", json=body, headers=self._headers
            )
        except httpx.HTTPError as exc:
            raise QdrantUnavailable(f"request to {path} failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise QdrantUnavailable(f"{path} returned HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise QdrantUnavailable(f"{path} returned a non-JSON body") from exc

    @staticmethod
    def _check_collection(name: str) -> str:
        if not COLLECTION.match(name):
            raise ReadOnlyViolation("collection names must be plain identifiers")
        return name

    def version(self) -> str | None:
        data = self._send("GET", "/")
        return data.get("version") if isinstance(data, dict) else None

    def list_collections(self) -> list[str]:
        data = self._send("GET", "/collections")
        return [c["name"] for c in data["result"]["collections"]]

    def collection_info(self, name: str) -> dict[str, Any]:
        data: dict[str, Any] = self._send("GET", f"/collections/{self._check_collection(name)}")
        result: dict[str, Any] = data["result"]
        return result

    def collection_aliases(self, name: str) -> list[str]:
        data = self._send("GET", f"/collections/{self._check_collection(name)}/aliases")
        return [a["alias_name"] for a in data["result"]["aliases"]]

    def all_aliases(self) -> list[dict[str, str]]:
        data = self._send("GET", "/aliases")
        return list(data["result"]["aliases"])

    def snapshots(self, name: str) -> list[str]:
        data = self._send("GET", f"/collections/{self._check_collection(name)}/snapshots")
        return [s["name"] for s in data["result"]]

    def count(self, name: str, *, filter_: dict[str, Any] | None = None) -> int:
        body: dict[str, Any] = {"exact": True}
        if filter_ is not None:
            body["filter"] = filter_
        data = self._send("POST", f"/collections/{self._check_collection(name)}/points/count", body)
        return int(data["result"]["count"])
