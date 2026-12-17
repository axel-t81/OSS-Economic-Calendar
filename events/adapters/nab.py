"""NAB Monthly Business Survey discovery and strict national Table 1 parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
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

NAB_HOST = "www.nab.com.au"
NAB_DOCUMENT_HOST = "news.nab.com.au"
NAB_ROOT = f"https://{NAB_HOST}"
INDEX_URL = f"{NAB_ROOT}/business/insights/economic-commentary"
SURVEY_RELEASE = "NAB Monthly Business Survey"
CONDITIONS = "NAB Business Conditions"
CONFIDENCE = "NAB Business Confidence"
SUPPORTED_INDICATORS = {SURVEY_RELEASE: frozenset({CONDITIONS, CONFIDENCE})}
EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {}

_ARTICLE_PATH = "/business/insights/economic-commentary/"
_MONTH_HEADER = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(\d{2})\b")
_ROW_LABELS = {CONDITIONS: "Business conditions", CONFIDENCE: "Business confidence"}
_SHORT_MONTHS = {
    name: number
    for number, name in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
        start=1,
    )
}


class MonthlyBusinessSurveyAdapter:
    source_url = INDEX_URL
    parser_version = "nab-monthly-business-survey-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        shared = client or HttpClient()
        self.publishers = {
            host: PublisherClient(host, client=shared) for host in (NAB_HOST, NAB_DOCUMENT_HOST)
        }

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = single_period(events, SUPPORTED_INDICATORS[SURVEY_RELEASE])
        release_date = _one_release_date(events)
        index, index_response = self.publishers[NAB_HOST].html(self.source_url)
        article_url = self._discover_article(index, period, release_date)
        article, article_response = self.publishers[NAB_HOST].html(article_url)
        _validate_article(article, period, release_date)
        document_url = self._discover_document(article, article_url)
        publisher = self._publisher(document_url)
        document_response = publisher.get(document_url)
        pages = pdf_pages(document_response)
        _validate_document(pages, period, release_date)
        requested = {event.indicator.name for event in events}
        values = _read_table(pages, period, requested)
        results = [
            PublisherResult(
                event.indicator,
                period,
                actual=values[event.indicator.name][0],
                previous=values[event.indicator.name][1],
                evidence=(
                    f"NAB article: {article_url}; PDF: {document_response.url}; national Australia "
                    f"Table 1 {text(_ROW_LABELS[event.indicator.name])} row, Net balance, "
                    f"{_short_month(period)} actual and {_short_month(shift_month(period, -1))} "
                    "previous column. Both are seasonally adjusted; previous is the current "
                    "survey's printed, potentially revised prior figure."
                ),
            )
            for event in events
        ]
        return SourceResult(
            results,
            document_response.url,
            retrieved_at(index_response, article_response, document_response),
            self.parser_version,
            notes=(
                "NAB Monthly Business Survey national Table 1 values are returned from one PDF "
                "and written atomically. Article and document URLs were discovered from NAB pages. "
                "The previous value is the current table's previous-month column, not an earlier "
                "release's first print. An undiscoverable, inaccessible or ambiguous report stays "
                "on the reviewed manual CSV path."
            ),
        )

    def _discover_article(self, page: BeautifulSoup, period: date, release_date: date) -> str:
        expected = f"{SURVEY_RELEASE} - {month_label(period)}"
        matches = set()
        for anchor in page.find_all("a", href=True):
            if text(anchor.get_text(" ")) != expected:
                continue
            url = self.publishers[NAB_HOST].url(self.source_url, anchor["href"])
            if not urlsplit(url).path.startswith(_ARTICLE_PATH):
                raise CollectionFetchError("NAB survey article link has an unexpected path")
            published = _article_date(anchor)
            if release_date <= published <= release_date + timedelta(days=7):
                matches.add(url)
        if len(matches) == 1:
            return matches.pop()
        if matches:
            raise CollectionFetchError(f"ambiguous NAB survey articles for {month_label(period)}")
        raise CollectionFetchError(
            "NAB economic-commentary index has no accessible survey article for "
            f"{month_label(period)}"
        )

    def _discover_document(self, page: BeautifulSoup, article_url: str) -> str:
        urls = {
            urljoin(article_url, anchor["href"])
            for anchor in page.find_all("a", href=True)
            if urlsplit(urljoin(article_url, anchor["href"])).path.lower().endswith(".pdf")
        }
        if len(urls) != 1:
            raise CollectionFetchError("NAB survey article must link exactly one full-report PDF")
        url = urls.pop()
        self._publisher(url).url(article_url, url)
        return url

    def _publisher(self, url: str) -> PublisherClient:
        try:
            host = urlsplit(url).hostname
        except ValueError as exc:
            raise CollectionFetchError("NAB document URL is malformed") from exc
        if host not in self.publishers:
            raise CollectionFetchError("NAB document link left the expected publisher hosts")
        return self.publishers[host]


def _one_release_date(events: Sequence[Event]) -> date:
    dates = {timezone.localtime(event.release_at).date() for event in events}
    if len(dates) != 1:
        raise CollectionFetchError("NAB survey events have mixed release dates")
    return dates.pop()


def _article_date(anchor: Tag) -> date:
    parent = anchor
    for _ in range(5):
        parent = parent.parent
        if not isinstance(parent, Tag):
            break
        times = parent.find_all("time", limit=2)
        if len(times) == 1:
            value = times[0].get("datetime") or times[0].get_text(" ")
            return _parse_article_date(text(value))
    raise CollectionFetchError("NAB survey article card has no unambiguous publication date")


def _parse_article_date(value: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    for pattern in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise CollectionFetchError("NAB survey article card has an invalid publication date")


def _validate_article(page: BeautifulSoup, period: date, release_date: date) -> None:
    expected = f"{SURVEY_RELEASE} - {month_label(period)}"
    if page.title is None or text(page.title.get_text(" ")).split("|")[0].strip() != expected:
        raise CollectionFetchError("NAB article title does not match the survey reference month")
    times = page.find_all("time")
    dates = {
        _parse_article_date(text(item.get("datetime") or item.get_text(" "))) for item in times
    }
    if release_date not in dates:
        raise CollectionFetchError(
            "NAB article publication date does not match the scheduled release"
        )


def _validate_document(pages: tuple[PdfPage, ...], period: date, release_date: date) -> None:
    opening = " ".join(page.layout for page in pages[:2])
    normalized = " ".join(opening.split())
    title = re.compile(
        rf"NAB Monthly Business Survey\s*(?::|-)?\s*{month_name(period)}\s+{period.year}",
        re.IGNORECASE,
    )
    if title.search(normalized) is None:
        raise CollectionFetchError("NAB PDF title does not match the survey reference month")
    ordinal = rf"{release_date.day}(?:st|nd|rd|th)?"
    release = re.compile(
        rf"\b(?:Embargoed(?:\s+until)?|Release date|Released)\b[^;]{{0,120}}?\b"
        rf"{ordinal}\s+{release_date.strftime('%B')}\s+{release_date.year}\b",
        re.IGNORECASE,
    )
    if release.search(normalized) is None:
        raise CollectionFetchError(
            "NAB PDF release/embargo date does not match the scheduled release"
        )
    all_text = document_text(pages)
    if re.search(r"\bAustralia(?:n)?\b", all_text, re.IGNORECASE) is None:
        raise CollectionFetchError("NAB PDF does not establish its Australia/national scope")
    if re.search(r"All data seasonally adjusted", all_text, re.IGNORECASE) is None:
        raise CollectionFetchError("NAB PDF does not establish seasonally adjusted Table 1 data")


def _read_table(
    pages: tuple[PdfPage, ...], period: date, requested: set[str]
) -> dict[str, tuple[Decimal, Decimal]]:
    lines = document_lines(pages)
    captions = [
        index
        for index, line in enumerate(lines)
        if line.lower() == "table 1: key monthly business survey statistics"
    ]
    if len(captions) != 1:
        raise CollectionFetchError("NAB PDF must contain exactly one national Table 1 caption")
    section = lines[captions[0] + 1 :]
    for index, line in enumerate(section):
        if re.match(r"Table\s+\d+:", line, re.IGNORECASE):
            section = section[:index]
            break
    headers = []
    rows: dict[str, tuple[Decimal, Decimal]] = {}
    for line in section:
        month_headers = _MONTH_HEADER.findall(line)
        if len(month_headers) == 3 and not headers:
            headers = [_short_period(month, year) for month, year in month_headers]
            continue
        for name, label in _ROW_LABELS.items():
            if name not in requested or not line.lower().startswith(label.lower()):
                continue
            match = re.fullmatch(
                rf"{re.escape(label)}\s+Net balance\s+"
                r"([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)",
                line,
                re.IGNORECASE,
            )
            if match is None:
                raise CollectionFetchError(f"NAB Table 1 {label} row is not unambiguous")
            if name in rows:
                raise CollectionFetchError(f"NAB Table 1 has duplicate {label} rows")
            values = [number(value, context=f"NAB {label}") for value in match.groups()]
            rows[name] = (values[-1], values[-2])
    expected_headers = [shift_month(period, offset) for offset in (-2, -1, 0)]
    if headers != expected_headers:
        raise CollectionFetchError(
            "NAB Table 1 month columns do not match current and previous periods"
        )
    missing = requested - rows.keys()
    if missing:
        raise CollectionFetchError(
            f"NAB Table 1 is missing requested rows: {', '.join(sorted(missing))}"
        )
    return rows


def _short_period(month: str, year: str) -> date:
    return date(2000 + int(year), _SHORT_MONTHS[month], 1)


def _short_month(period: date) -> str:
    return f"{period.strftime('%b')}-{period.year % 100:02d}"


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    registry.register(
        source="nab",
        source_release=SURVEY_RELEASE,
        indicators=SUPPORTED_INDICATORS[SURVEY_RELEASE],
        adapter=MonthlyBusinessSurveyAdapter(client=client),
    )
