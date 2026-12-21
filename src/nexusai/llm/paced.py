"""Free-tier pacing for long measurement runs: a minimum interval between call starts, and a
bounded number of retries for retryable model errors (rate limit, timeout, server error).

Used by the evaluation command for both the answer model and the judge, so a quota hiccup does
not turn into a wrong score. A call that still fails after its retries raises as usual.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from nexusai.llm.base import LLMClient, LLMError, LLMResponse


class PacedLLM:
    def __init__(
        self,
        inner: LLMClient,
        *,
        interval_s: float = 0.0,
        retries: int = 0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_s < 0 or retries < 0:
            raise ValueError("interval_s and retries must not be negative")
        self._inner = inner
        self.model = inner.model
        self._interval_s = interval_s
        self._retries = retries
        self._sleep = sleep
        self._clock = clock
        self._last_start: float | None = None
        self.calls = 0
        self.retried = 0

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        self.calls += 1
        for attempt in range(self._retries + 1):
            if self._last_start is not None:
                # Back off further on each retry of the same call.
                wait = self._interval_s * (attempt + 1) - (self._clock() - self._last_start)
                if wait > 0:
                    self._sleep(wait)
            self._last_start = self._clock()
            try:
                return self._inner.complete(
                    system=system, user=user, json_mode=json_mode, timeout_s=timeout_s
                )
            except LLMError as exc:
                if not exc.retryable or attempt == self._retries:
                    raise
                self.retried += 1
        raise AssertionError("unreachable")  # pragma: no cover
