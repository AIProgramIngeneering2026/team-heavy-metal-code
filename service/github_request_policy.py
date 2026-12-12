import asyncio
from dataclasses import dataclass
from math import isfinite

import httpx

from service.github import Resolution


RETRYABLE_STATUSES = frozenset({500, 502, 503, 504})


@dataclass(frozen=True)
class GitHubRequestPolicy:
    """Bound the entire resolution and each HTTP attempt by elapsed time."""

    attempt_timeout: float = 3.0
    total_timeout: float = 8.0
    max_attempts: int = 2
    transport: httpx.AsyncBaseTransport | None = None

    def __post_init__(self) -> None:
        if not all(isfinite(value) and value > 0 for value in (
            self.attempt_timeout, self.total_timeout,
        )):
            raise ValueError("GitHub timeouts must be positive and finite")
        if self.max_attempts < 1:
            raise ValueError("GitHub requests require at least one attempt")

    def __call__(self, resolution: Resolution) -> tuple[str, str, str]:
        return asyncio.run(self._resolve(resolution))

    async def _resolve(self, resolution: Resolution) -> tuple[str, str, str]:
        async with httpx.AsyncClient(transport=self.transport) as client:
            async with asyncio.timeout(self.total_timeout):
                url, params = next(resolution)
                while True:
                    response = await self._get(client, url, params)
                    try:
                        url, params = resolution.send(response)
                    except StopIteration as result:
                        return result.value

    async def _get(
        self, client: httpx.AsyncClient, url: str, params: dict[str, str | int],
    ) -> httpx.Response:
        for attempt in range(1, self.max_attempts + 1):
            try:
                async with asyncio.timeout(self.attempt_timeout):
                    response = await client.get(url, params=params, timeout=self.attempt_timeout)
            except (TimeoutError, httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                if attempt == self.max_attempts:
                    raise
            else:
                if response.status_code not in RETRYABLE_STATUSES or attempt == self.max_attempts:
                    return response
