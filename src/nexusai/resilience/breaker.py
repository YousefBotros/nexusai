"""A per-process circuit breaker per dependency.

closed: calls go through; `failure_threshold` consecutive transient failures open it.
open: calls fail at once with `CircuitOpenError` until `reset_after` seconds have passed.
half-open: exactly one probe call goes through; success closes, failure reopens. Other calls
made while the probe is in flight still fail fast.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from enum import StrEnum

from nexusai.observability.metrics import CIRCUIT_STATE

logger = logging.getLogger(__name__)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


_STATE_VALUE = {BreakerState.CLOSED: 0, BreakerState.HALF_OPEN: 1, BreakerState.OPEN: 2}


class CircuitOpenError(RuntimeError):
    """The dependency failed repeatedly; the call was not attempted."""

    retryable = False

    def __init__(self, dependency: str, retry_after: float) -> None:
        super().__init__(f"{dependency} circuit is open")
        self.dependency = dependency
        self.retry_after = retry_after  # seconds until the breaker lets a probe through


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        reset_after: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1 or reset_after <= 0:
            raise ValueError("failure_threshold must be >= 1 and reset_after > 0")
        self.name = name
        self._threshold = failure_threshold
        self._reset_after = reset_after
        self._clock = clock
        self._lock = threading.Lock()
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False
        CIRCUIT_STATE.labels(name).set(0)

    @property
    def state(self) -> BreakerState:
        with self._lock:
            return self._state

    def before_call(self) -> None:
        """Raise `CircuitOpenError` unless this call may go through."""
        with self._lock:
            if self._state is BreakerState.CLOSED:
                return
            if self._state is BreakerState.OPEN:
                remaining = self._reset_after - (self._clock() - self._opened_at)
                if remaining > 0:
                    raise CircuitOpenError(self.name, retry_after=remaining)
                self._set(BreakerState.HALF_OPEN)
            if self._probe_in_flight:
                raise CircuitOpenError(self.name, retry_after=1.0)
            self._probe_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._probe_in_flight = False
            if self._state is not BreakerState.CLOSED:
                logger.info("circuit closed", extra={"dependency": self.name})
                self._set(BreakerState.CLOSED)

    def record_failure(self) -> None:
        with self._lock:
            self._probe_in_flight = False
            self._failures += 1
            if self._state is BreakerState.HALF_OPEN or self._failures >= self._threshold:
                if self._state is not BreakerState.OPEN:
                    logger.warning(
                        "circuit opened", extra={"dependency": self.name, "count": self._failures}
                    )
                self._opened_at = self._clock()
                self._set(BreakerState.OPEN)

    def _set(self, state: BreakerState) -> None:
        self._state = state
        CIRCUIT_STATE.labels(self.name).set(_STATE_VALUE[state])


_breakers: dict[str, CircuitBreaker] = {}
_registry_lock = threading.Lock()
_DEFAULTS: dict[str, float] = {"failure_threshold": 5, "reset_after": 30.0}
_defaults = dict(_DEFAULTS)


def configure_breakers(*, failure_threshold: int, reset_after: float) -> None:
    """Set the thresholds for this process. Existing breakers are replaced (closed)."""
    with _registry_lock:
        _defaults.update(failure_threshold=failure_threshold, reset_after=reset_after)
        _breakers.clear()


def breaker(name: str) -> CircuitBreaker:
    """The process-wide breaker for a dependency, created on first use."""
    with _registry_lock:
        found = _breakers.get(name)
        if found is None:
            found = CircuitBreaker(
                name,
                failure_threshold=int(_defaults["failure_threshold"]),
                reset_after=_defaults["reset_after"],
            )
            _breakers[name] = found
        return found


def reset_breakers() -> None:
    """Forget every breaker and the configured thresholds (tests, process restart)."""
    with _registry_lock:
        _breakers.clear()
        _defaults.clear()
        _defaults.update(_DEFAULTS)
