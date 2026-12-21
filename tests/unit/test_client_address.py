"""P10-01: the caller's address behind trusted proxies; forged X-Forwarded-For entries are
never believed."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from nexusai.api.client_address import client_address

PEER = "10.0.0.9"  # the socket peer: the proxy, when there is one


def request(forwarded: str | None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    return Request({"type": "http", "headers": headers, "client": (PEER, 443)})


def test_without_trusted_proxies_the_header_is_ignored() -> None:
    assert client_address(request("203.0.113.7"), trusted_hops=0) == PEER


def test_behind_one_proxy_the_address_it_appended_is_the_caller() -> None:
    # The caller sent "1.1.1.1" itself; the proxy appended what it saw.
    assert client_address(request("1.1.1.1, 203.0.113.7"), trusted_hops=1) == "203.0.113.7"


def test_behind_two_proxies_the_outer_proxys_entry_is_the_caller() -> None:
    forwarded = "1.1.1.1, 203.0.113.7, 10.1.1.1"
    assert client_address(request(forwarded), trusted_hops=2) == "203.0.113.7"


@pytest.mark.parametrize("forwarded", [None, "", "not-an-ip", " , "])
def test_an_unusable_header_falls_back_to_the_peer(forwarded: str | None) -> None:
    assert client_address(request(forwarded), trusted_hops=1) == PEER


def test_too_few_entries_fall_back_to_the_peer() -> None:
    assert client_address(request("203.0.113.7"), trusted_hops=2) == PEER


def test_ipv6_is_normalised() -> None:
    assert client_address(request("2001:DB8::0001"), trusted_hops=1) == "2001:db8::1"
