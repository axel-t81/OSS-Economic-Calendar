"""Cotality national Home Value Index discovery and PDF vintage parsing."""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from django.utils import timezone

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient
from ..models import Event
from ..services import PublisherResult
from .base import PublisherClient, number, retrieved_at, shift_month, text
from .documents import PdfPage, document_lines, document_text, pdf_pages
from .html_common import month_label, month_name, single_period

COTALITY_HOST = "www.cotality.com"
COTALITY_DOCUMENT_HOST = "discover.cotality.com"
COTALITY_ROOT = f"https://{COTALITY_HOST}"
INDEX_URL = f"{COTALITY_ROOT}/au/insights/all-insights"
HVI_RELEASE = "Cotality Home Value Index"
HVI_MOM = "Cotality Home Value Index (MoM)"
SUPPORTED_INDICATORS = {HVI_RELEASE: frozenset({HVI_MOM})}
EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {}

_ARTICLE_PATH = "/au/insights/articles/"
_INDEX_PATH = "/au/insights/all-insights"
_MAX_INDEX_PAGES = 3
_MAX_ARTICLE_CANDIDATES = 12
_PERCENT = r"[+-]?\d+(?:\.\d+)?%"
_GEOGRAPHIES = (
    "Sydney",
    "Melbourne",
    "Brisbane",
    "Adelaide",
    "Perth",
    "Hobart",
    "Darwin",
    "ACT",
    "Rest of NSW",
    "Rest of Vic.",
    "Rest of Qld",
    "Rest of SA",
    "Rest of WA",
    "Rest of Tas.",
    "Rest of NT",
    "Combined capitlas",
    "Combined regionals",
    "Australia",
)


class HomeValueIndexAdapter:
    source_url = INDEX_URL
    parser_version = "cotality-home-value-index-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        shared = client or HttpClient()
        self.web = PublisherClient(COTALITY_HOST, client=shared)
        self.documents = PublisherClient(COTALITY_DOCUMENT_HOST, client=shared)

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = single_period(events, SUPPORTED_INDICATORS[HVI_RELEASE])
        if len(events) != 1:
            raise CollectionFetchError("Cotality HVI collection expects exactly one event")
        event = events[0]
        release_at = timezone.localtime(event.release_at)
        index, index_response = self.web.html(self.source_url)
        candidates = self._article_candidates(index, release_at.date())
        matches = []
        for candidate in candidates:
            article, response = self.web.html(candidate)
            metadata = _article_metadata(article, candidate, period)
            if metadata is None:
                continue
            published, headline, document_url = metadata
            if release_at.date() <= published <= release_at.date() + timedelta(days=7):
                matches.append((candidate, response, headline, document_url))
        if len(matches) != 1:
            raise CollectionFetchError(
                f"expected one unambiguous Cotality HVI article for {month_label(period)}"
            )
        article_url, article_response, headline, document_url = matches[0]
        document_response = self.documents.get(document_url)
        pages = pdf_pages(document_response)
        _validate_document(pages, period, release_at)
        actual = _read_national_month(pages)
        if actual != headline:
            raise CollectionFetchError("Cotality article and PDF national monthly movements differ")
        previous = _read_original_previous_vintage(pages, period)
        previous_evidence = (
            "the previous reference month's original vintage is printed explicitly in the "
            "Prior month level of revision chart; its revised vintage is not substituted"
            if previous is not None
            else (
                "no readable explicit previous-month original vintage is printed; previous is blank"
            )
        )
        return SourceResult(
            [
                PublisherResult(
                    event.indicator,
                    period,
                    actual=actual,
                    previous=previous,
                    evidence=(
                        f"Cotality article: {article_url}; PDF: {document_response.url}; National "
                        f"row under Month for {month_label(period)}, cross-checked to the article "
                        f"headline. Previous: {previous_evidence}."
                    ),
                )
            ],
            document_response.url,
            retrieved_at(index_response, article_response, document_response),
            self.parser_version,
            notes=(
                "Cotality publication month is kept distinct from the preceding reference month. "
                "Only the national Month value is used; city, quarterly, annual, trend and total "
                "return measures are excluded. Article/PDF links are discovered, never "
                "constructed. "
                "Unreadable original-vintage evidence leaves previous blank and never clears a "
                "stored value."
            ),
        )

    def _article_candidates(self, first_page: BeautifulSoup, release_date: date) -> list[str]:
        candidates = []
        page = first_page
        for page_number in range(_MAX_INDEX_PAGES):
            for anchor in page.find_all("a", href=True):
                absolute = urljoin(self.source_url, anchor["href"])
                if not urlsplit(absolute).path.startswith(_ARTICLE_PATH):
                    continue
                url = self.web.url(self.source_url, absolute)
                published = _card_date(anchor)
                if published is not None and release_date <= published <= release_date + timedelta(
                    days=7
                ):
                    if url not in candidates:
                        candidates.append(url)
            if len(candidates) > _MAX_ARTICLE_CANDIDATES:
                raise CollectionFetchError("Cotality insights archive returned too many candidates")
            next_url = self._next_page(page)
            if next_url is None or page_number + 1 == _MAX_INDEX_PAGES:
                break
            page, _ = self.web.html(next_url)
        return candidates

    def _next_page(self, page: BeautifulSoup) -> str | None:
        links = []
        for anchor in page.find_all("a", href=True):
            rel = {str(value).lower() for value in anchor.get("rel", [])}
            if "next" in rel or text(anchor.get_text(" ")).lower() == "next page":
                url = self.web.url(self.source_url, anchor["href"])
                if urlsplit(url).path != _INDEX_PATH:
                    raise CollectionFetchError("Cotality archive pagination has an unexpected path")
                links.append(url)
        unique = set(links)
        if len(unique) > 1:
            raise CollectionFetchError("Cotality archive pagination is ambiguous")
        return unique.pop() if unique else None


def _card_date(anchor: Tag) -> date | None:
    parent = anchor
    for _ in range(5):
        parent = parent.parent
        if not isinstance(parent, Tag):
            break
        times = parent.find_all("time", limit=2)
        if len(times) == 1:
            return _card_publication_date(text(times[0].get("datetime") or times[0].get_text(" ")))
        fields = parent.find_all(attrs={"fs-list-field": "date"}, limit=2)
        if len(fields) == 1:
            return _card_publication_date(text(fields[0].get_text(" ")))
    return None


def _card_publication_date(value: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    for pattern in ("%B %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise CollectionFetchError("Cotality article card has an invalid publication date")


def _iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except ValueError as exc:
        raise CollectionFetchError("Cotality article has an invalid publication date") from exc


def _json_values(payload: object, key: str, depth: int = 0) -> Iterator[object]:
    if depth > 8:
        return
    if isinstance(payload, dict):
        for name, value in payload.items():
            if name == key:
                yield value
            yield from _json_values(value, key, depth + 1)
    elif isinstance(payload, list):
        for value in payload:
            yield from _json_values(value, key, depth + 1)


def _article_metadata(
    page: BeautifulSoup, article_url: str, period: date
) -> tuple[date, Decimal, str] | None:
    page_text = text(page.get_text(" "))
    direction = r"rose|fell|increased|decreased|grew|declined"
    pattern = re.compile(
        rf"Cotality(?:'|’)s national Home Value Index (?P<direction>{direction})"
        rf"(?: by)? (?P<value>[+-]?\d+(?:\.\d+)?)% in {month_name(period)}\b",
        re.IGNORECASE,
    )
    observations = set()
    for match in pattern.finditer(page_text):
        value = number(match.group("value"), context="Cotality article national movement")
        if match.group("direction").lower() in {"fell", "decreased", "declined"}:
            value = -abs(value)
        else:
            value = abs(value)
        observations.add(value)
    flat_pattern = re.compile(
        rf"Cotality(?:'|’)s national Home Value Index (?:was|remained) "
        rf"(?:flat|unchanged) in {month_name(period)}\s*"
        rf"\((?P<value>[+-]?\d+(?:\.\d+)?)%\)",
        re.IGNORECASE,
    )
    for match in flat_pattern.finditer(page_text):
        value = number(match.group("value"), context="Cotality article flat national movement")
        if value != 0:
            raise CollectionFetchError(
                "Cotality flat/unchanged headline must print a zero movement"
            )
        observations.add(value)
    if not observations:
        return None
    if len(observations) != 1:
        raise CollectionFetchError("Cotality article has conflicting national HVI headlines")
    dates = set()
    for script in page.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError) as exc:
            raise CollectionFetchError("Cotality article metadata is not valid JSON") from exc
        for value in _json_values(payload, "datePublished"):
            if isinstance(value, str):
                dates.add(_iso_date(value))
    if len(dates) != 1:
        raise CollectionFetchError("Cotality HVI article has no unambiguous publication date")
    documents = {
        urljoin(article_url, anchor["href"])
        for anchor in page.find_all("a", href=True)
        if urlsplit(urljoin(article_url, anchor["href"])).path.lower().endswith(".pdf")
    }
    if len(documents) != 1:
        raise CollectionFetchError("Cotality HVI article must link exactly one full-report PDF")
    document_url = documents.pop()
    parts = urlsplit(document_url)
    if parts.hostname != COTALITY_DOCUMENT_HOST or not parts.path.startswith("/hubfs/"):
        raise CollectionFetchError("Cotality PDF link left the expected document host/path")
    return dates.pop(), observations.pop(), document_url


def _validate_document(pages: tuple[PdfPage, ...], period: date, release_at: datetime) -> None:
    normalized = document_text(pages)
    publication = shift_month(period, 1)
    if (
        re.search(rf"Home Value Index\s+{month_label(publication)}", normalized, re.IGNORECASE)
        is None
    ):
        raise CollectionFetchError("Cotality PDF cover month does not match publication month")
    last_day = calendar.monthrange(period.year, period.month)[1]
    if (
        re.search(
            rf"Index results as at {last_day} {month_label(period)}", normalized, re.IGNORECASE
        )
        is None
    ):
        raise CollectionFetchError("Cotality PDF reference date does not match the reference month")
    ordinal = rf"{release_at.day}(?:st|nd|rd|th)?"
    embargo = re.search(
        rf"\bEMBARGOED\b[^.]{{0,140}}?\b{ordinal}\s+{release_at.strftime('%B')}\s+"
        rf"{release_at.year}\b",
        normalized,
        re.IGNORECASE,
    )
    if embargo is None:
        raise CollectionFetchError("Cotality PDF embargo date does not match the scheduled release")
    printed_times = re.findall(r"\b(\d{1,2}):(\d{2})\s*(am|pm)\b", embargo.group(0), re.IGNORECASE)
    if len(printed_times) != 1:
        raise CollectionFetchError("Cotality PDF must print one unambiguous embargo time")
    hour, minute, meridiem = printed_times[0]
    parsed_hour = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
    if time(parsed_hour, int(minute)) != release_at.time().replace(second=0, microsecond=0):
        raise CollectionFetchError("Cotality PDF embargo time does not match the scheduled release")


def _read_national_month(pages: tuple[PdfPage, ...]) -> Decimal:
    lines = document_lines(pages)
    observations = set()
    for index, line in enumerate(lines):
        header_index = index
        if (
            re.search(
                r"Change in dwelling values\s*Month Quarter Annual Total return Median value$",
                line,
                re.IGNORECASE,
            )
            is None
        ):
            if (
                line.lower() == "change in dwelling values"
                and index + 1 < len(lines)
                and lines[index + 1].lower() == "month quarter annual total return median value"
            ):
                header_index = index + 1
            else:
                continue
        for row in lines[header_index + 1 : header_index + 13]:
            if not row.startswith("National "):
                continue
            fields = row.split()
            if len(fields) != 6 or any(
                re.fullmatch(_PERCENT, value) is None for value in fields[1:5]
            ):
                raise CollectionFetchError("Cotality National monthly row has unexpected columns")
            if re.fullmatch(r"\$\d+(?:,\d{3})*", fields[5]) is None:
                raise CollectionFetchError(
                    "Cotality National row has an invalid median-value column"
                )
            observations.add(number(fields[1], context="Cotality National Month value"))
    if len(observations) != 1:
        raise CollectionFetchError("expected one unambiguous Cotality National Month value")
    return observations.pop()


def _read_original_previous_vintage(pages: tuple[PdfPage, ...], period: date) -> Decimal | None:
    previous_period = shift_month(period, -1)
    matching_pages = [page for page in pages if "Prior month level of revision" in page.plain]
    if not matching_pages:
        return None
    if len(matching_pages) != 1:
        return None
    lines = [
        " ".join(line.split()) for line in matching_pages[0].plain.splitlines() if line.strip()
    ]
    required = (
        f"Monthly change in {month_label(previous_period)}",
        f"Revision in monthly change for {month_label(previous_period)}:",
    )
    if any(sum(label in line for line in lines) != 1 for label in required):
        return None
    geography_indexes = [
        index
        for index in range(len(lines) - len(_GEOGRAPHIES) + 1)
        if _geography_list(lines[index : index + len(_GEOGRAPHIES)])
    ]
    if len(geography_indexes) != 2:
        return None
    first, second = geography_indexes
    count = len(_GEOGRAPHIES)
    if first < count or second != first + count + 2 * count:
        return None
    revisions = lines[first - count : first]
    vintages = lines[first + count : second]
    if len(vintages) != 2 * count or any(
        re.fullmatch(_PERCENT, value) is None for value in (*revisions, *vintages)
    ):
        return None
    footer = " ".join(lines[second + count :])
    previous_label = f"{previous_period.strftime('%b')} {previous_period.year % 100:02d} vintage"
    current_label = f"{period.strftime('%b')} {period.year % 100:02d} vintage"
    if footer != f"{previous_label} {current_label}":
        return None
    return number(vintages[count - 1], context="Cotality original previous-month vintage")


def _geography_list(lines: list[str]) -> bool:
    if len(lines) != len(_GEOGRAPHIES):
        return False
    return all(
        actual == expected or (expected == "Combined capitlas" and actual == "Combined capitals")
        for actual, expected in zip(lines, _GEOGRAPHIES, strict=True)
    )


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    registry.register(
        source="cotality",
        source_release=HVI_RELEASE,
        indicators=SUPPORTED_INDICATORS[HVI_RELEASE],
        adapter=HomeValueIndexAdapter(client=client),
    )
