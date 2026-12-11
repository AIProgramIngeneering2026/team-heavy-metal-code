from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite
from time import monotonic

import httpx

from service.github import HttpGet


RETRYABLE_STATUSES = frozenset({500, 502, 503, 504})


@dataclass(frozen=True)
class GitHubRequestPolicy:
    """Create a GET policy with a shared time budget for one resolve() call.

    HTTPX applies the timeout to each network phase. The elapsed-time checks
    also reject late responses and prevent further attempts outside the budget.
    """

    attempt_timeout: float = 3.0
    total_timeout: float = 8.0
    max_attempts: int = 2
    clock: Callable[[], float] = monotonic

    def __post_init__(self) -> None:
        if not all(isfinite(value) and value > 0 for value in (
            self.attempt_timeout, self.total_timeout,
        )):
            raise ValueError("GitHub timeouts must be positive and finite")
        if self.max_attempts < 1:
            raise ValueError("GitHub requests require at least one attempt")

    def __call__(self, client: httpx.Client) -> HttpGet:
        deadline = self.clock() + self.total_timeout

        def get(url: str, *, params: Mapping[str, str | int]) -> httpx.Response:
            attempts_left = self.max_attempts
            while True:
                started = self.clock()
                remaining = deadline - started
                if remaining <= 0:
                    raise httpx.TimeoutException("GitHub resolution deadline exceeded")
                timeout = min(self.attempt_timeout, remaining)
                attempts_left -= 1

                try:
                    response = client.get(url, params=params, timeout=timeout)
                    finished = self.clock()
                    if finished >= deadline or finished - started >= timeout:
                        raise httpx.TimeoutException("GitHub response exceeded its timeout")
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                    if not attempts_left or self.clock() >= deadline:
                        raise
                else:
                    if response.status_code not in RETRYABLE_STATUSES or not attempts_left:
                        return response

        return get
