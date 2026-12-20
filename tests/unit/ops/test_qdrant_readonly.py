"""Qdrant read-only client: allowed reads pass; write-capable requests are refused unsent."""

from __future__ import annotations

import httpx
import pytest

from nexusai.ops.qdrant_readonly import (
    ALLOWED,
    QdrantUnavailable,
    ReadOnlyQdrant,
    ReadOnlyViolation,
    is_allowed,
)


def client_with(calls: list[httpx.Request], *, answer: dict | None = None) -> ReadOnlyQdrant:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=answer or {"result": {}, "status": "ok"})

    return ReadOnlyQdrant("http://qdrant.test", transport=httpx.MockTransport(handler))


READS = [
    ("GET", "/"),
    ("GET", "/readyz"),
    ("GET", "/collections"),
    ("GET", "/collections/nexusai_documents"),
    ("GET", "/collections/nexusai_documents/aliases"),
    ("GET", "/collections/nexusai_documents/snapshots"),
    ("GET", "/aliases"),
    ("POST", "/collections/nexusai_documents/points/count"),
]

WRITES = [
    ("PUT", "/collections/x"),  # create collection
    ("DELETE", "/collections/x"),  # delete collection
    ("PATCH", "/collections/x"),  # update collection
    ("POST", "/collections"),  # create via collections root
    ("POST", "/collections/x/index"),  # create payload index
    ("POST", "/collections/x/points"),  # upsert/scroll variants
    ("PUT", "/collections/x/points"),  # upsert
    ("POST", "/collections/x/points/delete"),  # delete points
    ("POST", "/collections/x/points/payload"),  # set payload
    ("PUT", "/collections/x/points/payload"),
    ("POST", "/collections/x/snapshots"),  # create snapshot
    ("POST", "/collections/x/snapshots/recover"),  # restore snapshot
    ("DELETE", "/collections/x/snapshots/s1"),  # delete snapshot
    ("POST", "/collections/aliases"),  # change aliases
    ("POST", "/collections/x/points/scroll"),  # not on the read allowlist
    ("GET", "/collections/x/points/payload"),  # wrong method for a write path
]


@pytest.mark.parametrize(("method", "path"), READS)
def test_read_endpoints_are_sent(method: str, path: str) -> None:
    calls: list[httpx.Request] = []
    qdrant = client_with(calls)
    qdrant._send(method, path, {"exact": True} if method == "POST" else None)  # noqa: SLF001
    assert len(calls) == 1 and calls[0].method == method and calls[0].url.path == path


@pytest.mark.parametrize(("method", "path"), WRITES)
def test_write_capable_requests_are_refused_before_any_network_call(method: str, path: str) -> None:
    calls: list[httpx.Request] = []
    qdrant = client_with(calls)
    with pytest.raises(ReadOnlyViolation):
        qdrant._send(method, path, {"points": []})  # noqa: SLF001
    assert calls == []


@pytest.mark.parametrize("name", ["../etc", "a/b", "x;drop", "", "x" * 129, "name with space"])
def test_collection_names_must_be_plain_identifiers(name: str) -> None:
    calls: list[httpx.Request] = []
    qdrant = client_with(calls)
    with pytest.raises(ReadOnlyViolation):
        qdrant.collection_info(name)
    assert calls == []


def test_count_request_body_contains_only_exact_and_filter() -> None:
    calls: list[httpx.Request] = []
    qdrant = client_with(calls, answer={"result": {"count": 7}})
    assert qdrant.count("nexusai_documents", filter_={"must": []}) == 7
    import json

    body = json.loads(calls[0].content)
    assert set(body) == {"exact", "filter"}


def test_every_request_the_client_ever_sends_matches_the_allowlist() -> None:
    calls: list[httpx.Request] = []
    replies = {
        "/": {"version": "1.12.4"},
        "/collections": {"result": {"collections": [{"name": "nexusai_documents"}]}},
        "/aliases": {"result": {"aliases": []}},
        "/collections/nexusai_documents": {"result": {}},
        "/collections/nexusai_documents/aliases": {"result": {"aliases": []}},
        "/collections/nexusai_documents/snapshots": {"result": []},
        "/collections/nexusai_documents/points/count": {"result": {"count": 1}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=replies[request.url.path])

    qdrant = ReadOnlyQdrant("http://qdrant.test", transport=httpx.MockTransport(handler))
    qdrant.version()
    qdrant.list_collections()
    qdrant.all_aliases()
    qdrant.collection_info("nexusai_documents")
    qdrant.collection_aliases("nexusai_documents")
    qdrant.snapshots("nexusai_documents")
    qdrant.count("nexusai_documents")
    assert len(calls) == 7 and all(is_allowed(r.method, r.url.path) for r in calls)


def test_the_allowlist_contains_no_write_methods() -> None:
    assert all(method == "GET" for method, _ in ALLOWED if method != "POST")
    assert [m for m, _ in ALLOWED if m == "POST"] == ["POST"]  # only the count endpoint


def test_an_unreachable_server_is_reported_not_raised_as_a_crash() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    qdrant = ReadOnlyQdrant("http://qdrant.test", transport=httpx.MockTransport(handler))
    with pytest.raises(QdrantUnavailable):
        qdrant.version()


def test_an_error_status_is_reported_as_unavailable() -> None:
    qdrant = ReadOnlyQdrant(
        "http://qdrant.test", transport=httpx.MockTransport(lambda r: httpx.Response(503, json={}))
    )
    with pytest.raises(QdrantUnavailable, match="503"):
        qdrant.list_collections()


def test_the_api_key_is_sent_in_a_header_and_never_in_the_url() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": {"collections": []}})

    qdrant = ReadOnlyQdrant(
        "http://qdrant.test", api_key="secret-value", transport=httpx.MockTransport(handler)
    )
    qdrant.list_collections()
    assert calls[0].headers["api-key"] == "secret-value"
    assert "secret-value" not in str(calls[0].url)


def test_a_malformed_listing_raises_so_the_inventory_layer_can_report_it() -> None:
    """The client does not hide parse failures. collect_qdrant converts them (tested there)."""
    qdrant = ReadOnlyQdrant(
        "http://qdrant.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"oops": 1})),
    )
    with pytest.raises(KeyError):
        qdrant.list_collections()
