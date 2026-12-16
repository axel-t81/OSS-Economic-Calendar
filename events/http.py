"""Small, publisher-independent HTTP client for source adapters."""

import math
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException
from types import MappingProxyType
from typing import Any

from django.utils import timezone

_READ_CHUNK_BYTES = 64 * 1024


class HttpError(Exception):
    """A request failed without returning a usable response."""


class ResponseTooLarge(HttpError):
    """A response exceeded the configured body-size limit."""


@dataclass(frozen=True, slots=True)
class HttpPolicy:
    """Resource and request-frequency limits shared by a client's requests."""

    timeout_seconds: float = 15.0
    min_interval_seconds: float = 1.0
    max_response_bytes: int = 5 * 1024 * 1024
    user_agent: str = "OSS-Economic-Calendar/1.0 (open-source economic calendar)"

    def __post_init__(self) -> None:
        for name in ("timeout_seconds", "min_interval_seconds"):
            value = getattr(self, name)
            try:
                valid = math.isfinite(value) and value > 0
            except TypeError:
                valid = False
            if not valid:
                raise ValueError(f"{name} must be positive and finite")
        if (
            isinstance(self.max_response_bytes, bool)
            or not isinstance(self.max_response_bytes, int)
            or self.max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        if not isinstance(self.user_agent, str) or not self.user_agent.strip():
            raise ValueError("user_agent must not be blank")


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """An immutable snapshot of a successful or not-modified HTTP response."""

    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes
    retrieved_at: datetime
    not_modified: bool = False

    def __post_init__(self) -> None:
        # A frozen dataclass does not make a mutable headers dict immutable.
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


class HttpClient:
    """Fetch URLs with per-client pacing and bounded, streamed body reads."""

    def __init__(
        self,
        policy: HttpPolicy | None = None,
        *,
        opener: Any = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.policy = policy if policy is not None else HttpPolicy()
        if opener is None:
            self._open = urllib.request.urlopen
        elif callable(opener):
            self._open = opener
        else:
            self._open = opener.open
        self._clock = clock
        self._sleep = sleep
        self._last_request_at: float | None = None

    def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> HttpResponse:
        """GET a URL, optionally revalidating stored entity tags and timestamps."""
        headers = {"User-Agent": self.policy.user_agent}
        if etag is not None:
            headers["If-None-Match"] = etag
        if last_modified is not None:
            headers["If-Modified-Since"] = last_modified
        request = urllib.request.Request(url, headers=headers, method="GET")

        self._wait_for_turn()
        try:
            with self._open(request, timeout=self.policy.timeout_seconds) as response:
                return self._read_response(response, url)
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                try:
                    return self._read_response(exc, url)
                finally:
                    exc.close()
            exc.close()
            raise HttpError(f"HTTP {exc.code} from {_safe_url(url)}") from exc
        except HttpError:
            raise
        except (urllib.error.URLError, HTTPException, OSError) as exc:
            # Network exception messages can contain credentials embedded in URLs.
            raise HttpError(f"Request to {_safe_url(url)} failed ({type(exc).__name__})") from exc

    def _wait_for_turn(self) -> None:
        now = self._clock()
        if self._last_request_at is not None:
            remaining = self.policy.min_interval_seconds - (now - self._last_request_at)
            if remaining > 0:
                self._sleep(remaining)
                now = self._clock()
        # Record the attempt even when opening the connection fails, so retries
        # through the same client cannot create an unpaced request burst.
        self._last_request_at = now

    def _read_response(self, response: Any, requested_url: str) -> HttpResponse:
        status = _response_status(response)
        url = _response_url(response, requested_url)
        headers = _response_headers(response)
        if status == 304:
            return HttpResponse(
                url=url,
                status=status,
                headers=headers,
                body=b"",
                retrieved_at=timezone.now(),
                not_modified=True,
            )
        if not 200 <= status < 300:
            raise HttpError(f"HTTP {status} from {_safe_url(url)}")

        limit = self.policy.max_response_bytes
        declared_size = _content_length(headers)
        if declared_size is not None and declared_size > limit:
            raise ResponseTooLarge(f"Response from {_safe_url(url)} exceeds the {limit}-byte limit")

        body = bytearray()
        while True:
            # Read at most one byte beyond the remaining allowance. This detects
            # an oversized body without allocating an unbounded response buffer.
            read_size = min(_READ_CHUNK_BYTES, limit - len(body) + 1)
            chunk = response.read(read_size)
            if not chunk:
                break
            if len(body) + len(chunk) > limit:
                raise ResponseTooLarge(
                    f"Response from {_safe_url(url)} exceeds the {limit}-byte limit"
                )
            body.extend(chunk)

        return HttpResponse(
            url=url,
            status=status,
            headers=headers,
            body=bytes(body),
            retrieved_at=timezone.now(),
        )


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        status = getcode() if callable(getcode) else response.code
    return int(status)


def _response_url(response: Any, fallback: str) -> str:
    geturl = getattr(response, "geturl", None)
    url = geturl() if callable(geturl) else getattr(response, "url", fallback)
    return str(url or fallback)


def _response_headers(response: Any) -> dict[str, str]:
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(response, "hdrs", None)
    if headers is None:
        return {}
    return {str(name): str(value) for name, value in headers.items()}


def _content_length(headers: Mapping[str, str]) -> int | None:
    value = next(
        (value for name, value in headers.items() if name.lower() == "content-length"),
        None,
    )
    if value is None:
        return None
    try:
        size = int(value)
    except ValueError:
        return None
    return size if size >= 0 else None


def _safe_url(url: str) -> str:
    """Remove user-info, query, and fragment data from diagnostic URLs."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc.rpartition("@")[2]
        return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))
    except (TypeError, ValueError):
        return "<invalid URL>"
