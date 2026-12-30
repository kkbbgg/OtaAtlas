"""Rate-limited, retrying HTTP transport shared by all adapters."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from loguru import logger

from ..core.errors import NetworkError, RateLimitedError, UpstreamError
from .config import AppSettings
from .ratelimit import RateLimiter
from .redact import redact_text, redact_url, url_for_log

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 120.0


class HttpTransport:
    def __init__(
        self,
        settings: AppSettings,
        *,
        limiter: RateLimiter | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        self._http = settings.http
        self._limiter = limiter or RateLimiter(settings.http.jitter)
        self._sleep = sleep
        self._client = client or httpx.Client(
            http2=settings.http.http2,
            follow_redirects=False,
            timeout=httpx.Timeout(settings.http.timeout_read, connect=settings.http.timeout_connect),
            headers={"User-Agent": settings.http.user_agent},
            trust_env=True,
        )

    @property
    def client(self) -> httpx.Client:
        return self._client

    @property
    def settings(self) -> AppSettings:
        return self._settings

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HttpTransport":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _interval(self, bucket: str) -> float:
        if bucket == "api":
            return self._http.api_min_interval
        if bucket == "resolve":
            return self._http.resolve_min_interval
        return 0.0

    def _backoff(self, attempt: int) -> float:
        return (self._http.backoff_base ** attempt) + random.uniform(0.0, 0.5)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        value = response.headers.get("retry-after")
        if not value:
            return None
        try:
            seconds = float(value)
        except ValueError:
            return None
        return min(max(seconds, 0.0), MAX_RETRY_AFTER)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        data: Any = None,
        json: Any = None,
        bucket: str = "api",
        follow_redirects: bool = False,
        max_retries: int | None = None,
    ) -> httpx.Response:
        host = urlsplit(url).hostname or ""
        interval = self._interval(bucket)
        retries = max(1, self._http.max_retries if max_retries is None else max_retries)
        last_error: Exception | None = None

        for attempt in range(1, retries + 1):
            self._limiter.wait(f"{bucket}:{host}", interval)
            try:
                response = self._client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    data=data,
                    json=json,
                    follow_redirects=follow_redirects,
                )
            except httpx.TransportError as exc:
                last_error = exc
                logger.warning("network error {} {} ({})", method, url_for_log(url), type(exc).__name__)
                if attempt < retries:
                    self._sleep(self._backoff(attempt))
                    continue
                raise NetworkError(
                    f"网络请求失败（{type(exc).__name__}）",
                    details={"host": host, "method": method},
                ) from exc

            status = response.status_code
            logger.debug("{} {} -> {}", method, url_for_log(url), status)

            if status in RETRYABLE_STATUS and attempt < retries:
                wait = self._retry_after(response)
                if wait is None:
                    wait = self._backoff(attempt)
                logger.info("retryable status {} for {} {}, waiting {:.1f}s", status, method, host, wait)
                self._sleep(wait)
                continue

            if status == 429:
                raise RateLimitedError(
                    "上游返回 429（请求过于频繁）",
                    details={"host": host, "method": method},
                )
            if status >= 400:
                snippet = ""
                try:
                    snippet = redact_text(response.text[:300])
                except Exception:  # pragma: no cover - binary bodies
                    snippet = ""
                raise UpstreamError(
                    f"上游返回 HTTP {status}",
                    status=status,
                    url=url_for_log(url),
                    snippet=snippet,
                    hint="稍后重试；若持续出现，可能是接口变更或当前网络被限制。",
                )
            return response

        raise NetworkError(f"网络请求失败：{type(last_error).__name__ if last_error else 'unknown'}")


__all__ = ["HttpTransport", "redact_url", "url_for_log"]
