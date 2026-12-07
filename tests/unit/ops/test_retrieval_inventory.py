"""Inventory report semantics: three-valued existence, and the Qdrant-unreachable regression."""

from __future__ import annotations

import json

import httpx

from nexusai.ops.qdrant_readonly import ReadOnlyQdrant
from nexusai.ops.retrieval_inventory import build_report, collect_qdrant, describe_collection

COLLECTION_INFO = {
    "status": "green",
    "points_count": 3,
    "config": {
        "params": {
            "vectors": {"dense": {"size": 1024, "distance": "Cosine"}},
            "sparse_vectors": {"sparse": {}},
        }
    },
    "payload_schema": {
        "org_id": {"data_type": "keyword", "points": 3},
        "is_current": {"data_type": "bool", "points": 3},
    },
}


def server(*, collections: list[str], unreachable: bool = False):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if unreachable:
            raise httpx.ConnectError("refused")
        path = request.url.path
        if path == "/":
            return httpx.Response(200, json={"title": "qdrant", "version": "1.12.4"})
        if path == "/collections":
            return httpx.Response(
                200, json={"result": {"collections": [{"name": n} for n in collections]}}
            )
        if path == "/aliases":
            return httpx.Response(200, json={"result": {"aliases": []}})
        if path.endswith("/aliases"):
            return httpx.Response(200, json={"result": {"aliases": []}})
        if path.endswith("/snapshots"):
            return httpx.Response(200, json={"result": []})
        if path.endswith("/points/count"):
            body = json.loads(request.content)
            return httpx.Response(200, json={"result": {"count": 3 if "filter" not in body else 1}})
        if path.startswith("/collections/"):
            return httpx.Response(200, json={"result": COLLECTION_INFO})
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler)


def client(transport: httpx.MockTransport) -> ReadOnlyQdrant:
    return ReadOnlyQdrant("http://qdrant.test", transport=transport)


# ---- regression: Qdrant unreachable must never report not_found ---------------------------
def test_unreachable_qdrant_reports_known_collections_as_unknown_never_not_found() -> None:
    result = collect_qdrant(
        client(server(collections=[], unreachable=True)), known=["nexusai_documents"]
    )
    assert result["known_collections"]["nexusai_documents"]["status"] == "unknown"
    assert "not_found" not in json.dumps(result)


def test_unusable_listing_reports_known_collections_as_unknown_never_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json={"version": "1.12.4"})
        return httpx.Response(200, json={"unexpected": True})

    result = collect_qdrant(client(httpx.MockTransport(handler)), known=["nexusai_documents"])
    assert result["known_collections"]["nexusai_documents"]["status"] == "unknown"
    assert "not_found" not in json.dumps(result)


def test_a_successful_listing_reports_absence_as_not_found() -> None:
    result = collect_qdrant(client(server(collections=["other"])), known=["nexusai_documents"])
    assert result["known_collections"]["nexusai_documents"]["status"] == "not_found"


def test_a_successful_listing_reports_presence_as_present() -> None:
    result = collect_qdrant(
        client(server(collections=["nexusai_documents"])), known=["nexusai_documents"]
    )
    assert result["known_collections"]["nexusai_documents"]["status"] == "present"


def test_unreachable_qdrant_lists_the_collections_as_unverified() -> None:
    result = collect_qdrant(client(server(collections=[], unreachable=True)), known=[])
    assert any("unreachable" in item for item in result["unverified"])
    assert result["collections"] == {}


def test_a_reachable_server_is_described_with_verified_status() -> None:
    result = collect_qdrant(client(server(collections=["nexusai_documents"])), known=[])
    assert result["reachable"]["status"] == "verified"
    data = result["collections"]["nexusai_documents"]["data"]
    assert data["vectors"] == {"dense": {"size": 1024, "distance": "Cosine"}}
    assert data["sparse_vectors"] == {"sparse": {"modifier": "none"}}
    assert data["points_count_exact"] == 3


def test_missing_legacy_fields_are_counted_not_inferred() -> None:
    data = describe_collection(client(server(collections=["c"])), "c", aliases=[])
    assert set(data["points_missing_field"]) == {"document_type", "effective_date_int"}


def test_the_report_states_its_guarantees() -> None:
    report = build_report(None, None)
    assert report["qdrant"] == {"skipped": True}
    assert report["postgres"] == {"skipped": True}
    assert any("READ ONLY" in g for g in report["read_only_guarantees"])
