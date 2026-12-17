"""Shared, publisher-specific I/O and strict scalar parsing helpers."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..collector import CollectionFetchError
from ..http import HttpClient, HttpError, HttpResponse

_NUMBER = re.compile(r"^[+-]?(?:\d+(?:,\d{3})*|\d*)(?:\.\d+)?$")
_DASHES = str.maketrans(
    {character: "-" for character in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
)


def text(value: object) -> str:
    """Normalize publisher text without throwing away meaningful minus signs."""
    source = "" if value is None else str(value)
    normalized = unicodedata.normalize("NFKC", source).translate(_DASHES)
    return " ".join(normalized.split())


def number(value: object, *, context: str) -> Decimal:
    """Read a printed number; never turn an unavailable marker into zero."""
    cleaned = text(value).removesuffix("%").strip()
    if not _NUMBER.fullmatch(cleaned) or cleaned in {"", "+", "-", ".", "+.", "-."}:
        raise CollectionFetchError(f"{context}: expected one numeric value")
    try:
        return Decimal(cleaned.replace(",", ""))
    except InvalidOperation as exc:
        raise CollectionFetchError(f"{context}: expected one numeric value") from exc


def shift_month(period: date, months: int) -> date:
    """Move a first-of-month reference date without implicit day arithmetic."""
    if period.day != 1:
        raise CollectionFetchError("reference period must start on the first of a month")
    month_index = period.year * 12 + period.month - 1 + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def quarter_end(period: date) -> date:
    if period.month not in (1, 4, 7, 10) or period.day != 1:
        raise CollectionFetchError("quarterly reference period must start a quarter")
    return shift_month(period, 2)


class PublisherClient:
    """Bound adapter requests to one publisher and expose safe fetch failures."""

    def __init__(
        self,
        allowed_host: str,
        *,
        client: HttpClient | None = None,
        max_html_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        self.allowed_host = allowed_host
        self.client = client or HttpClient()
        self.max_html_bytes = max_html_bytes

    def url(self, base: str, href: str) -> str:
        url = urljoin(base, href)
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise CollectionFetchError("publisher link is malformed") from exc
        if (
            parts.scheme != "https"
            or parts.hostname != self.allowed_host
            or parts.username is not None
            or parts.password is not None
            or port not in (None, 443)
        ):
            raise CollectionFetchError("publisher link left the expected HTTPS host")
        return url

    def get(self, url: str) -> HttpResponse:
        self.url(url, "")
        try:
            response = self.client.get(url)
        except HttpError as exc:
            # HttpClient already removes query strings and credentials.
            raise CollectionFetchError(str(exc)) from exc
        self.url(response.url, "")
        if response.not_modified:
            raise CollectionFetchError("publisher returned 304 without a cached source body")
        if len(response.body) > self.max_html_bytes:
            raise CollectionFetchError("publisher response exceeded the adapter size limit")
        return response

    def html(self, url: str) -> tuple[BeautifulSoup, HttpResponse]:
        response = self.get(url)
        try:
            body = response.body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CollectionFetchError("publisher HTML was not valid UTF-8") from exc
        return BeautifulSoup(body, "html.parser"), response


def retrieved_at(*responses: HttpResponse) -> datetime:
    """Latest retrieval timestamp when a result required more than one page."""
    return max(response.retrieved_at for response in responses)
