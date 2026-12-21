"""Qdrant calls behind the `qdrant` circuit breaker (P9-01).

Transient: the client could not reach Qdrant or timed out (`ResponseHandlingException`, httpx
errors), or Qdrant answered 429/5xx. A 4xx (bad filter, missing collection) is a bug or a
configuration problem and is raised at once without counting against the breaker.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

import httpx
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nexusai.resilience.breaker import breaker
from nexusai.resilience.retry import RetryPolicy, call

T = TypeVar("T")


def qdrant_transient(exc: BaseException) -> bool:
    if isinstance(exc, ResponseHandlingException | httpx.HTTPError):
        return True
    if isinstance(exc, UnexpectedResponse):
        return exc.status_code is not None and (exc.status_code >= 500 or exc.status_code == 429)
    return False


def qdrant_call(fn: Callable[[], T], policy: RetryPolicy | None = None) -> T:
    from nexusai.resilience import default_policy  # the process policy, read per call

    return call(
        fn,
        breaker=breaker("qdrant"),
        policy=policy or default_policy(),
        is_transient=qdrant_transient,
    )
