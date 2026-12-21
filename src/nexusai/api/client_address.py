"""The caller's address, for per-address limits (sign-in, P5-04) behind a proxy (P10-01).

`X-Forwarded-For` is a list each proxy appends to; everything left of what our own proxies wrote
is whatever the caller sent, so it can be forged. With `trusted_hops` proxies in front of the API
(Cloud Run's front end is one), the caller is the entry that many places from the right: the
address the outermost trusted proxy saw. With 0, the header is ignored and the socket peer is
the caller, which is right only when nothing sits in front.

Anything unusable (too few entries, not an IP address) falls back to the socket peer: a
misconfiguration then groups callers together, which is safe for a limiter, instead of letting
a forged header pick a fresh bucket per request.
"""

from __future__ import annotations

import ipaddress

from starlette.requests import Request


def client_address(request: Request, *, trusted_hops: int) -> str:
    peer = request.client.host if request.client else "unknown"
    if trusted_hops <= 0:
        return peer
    entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",")]
    entries = [e for e in entries if e]
    if len(entries) < trusted_hops:
        return peer
    candidate = entries[-trusted_hops]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer
