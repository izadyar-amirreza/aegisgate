import math
import time
from collections.abc import Callable
from enum import StrEnum


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if failure_threshold <= 0 or recovery_timeout_seconds <= 0:
            raise ValueError("failure_threshold and recovery_timeout_seconds must be positive")
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at: float | None = None
        self._half_open_probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        if self._state is CircuitState.OPEN and self._opened_at is not None:
            elapsed = self._clock() - self._opened_at
            if elapsed >= self._recovery_timeout:
                return CircuitState.HALF_OPEN
        return self._state

    def retry_after_seconds(self) -> int:
        if self._state is CircuitState.HALF_OPEN:
            return 1
        if self._state is not CircuitState.OPEN or self._opened_at is None:
            return 0
        remaining = self._recovery_timeout - (self._clock() - self._opened_at)
        return max(1, math.ceil(remaining))

    def allow_request(self) -> bool:
        current = self.state
        if current is CircuitState.CLOSED:
            return True

        if current is CircuitState.HALF_OPEN:
            if self._state is CircuitState.OPEN:
                self._state = CircuitState.HALF_OPEN
                self._half_open_probe_in_flight = False
            if not self._half_open_probe_in_flight:
                self._half_open_probe_in_flight = True
                return True
            return False

        return False

    def record_success(self) -> None:
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at = None
        self._half_open_probe_in_flight = False

    def record_failure(self) -> None:
        self._failure_count += 1
        reached_limit = self._failure_count >= self._failure_threshold
        if self._state is CircuitState.HALF_OPEN or reached_limit:
            self._state = CircuitState.OPEN
            self._opened_at = self._clock()
            self._half_open_probe_in_flight = False