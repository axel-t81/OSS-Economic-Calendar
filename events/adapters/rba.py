"""Strict RBA adapters for Financial Aggregates, Commodity Prices and cash-rate decisions."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from django.utils import timezone

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient, HttpResponse
from ..models import Event
from ..services import PublisherResult
from .base import PublisherClient, number, retrieved_at, shift_month, text

RBA_HOST = "www.rba.gov.au"
RBA_ROOT = f"https://{RBA_HOST}"
FINANCIAL_AGGREGATES = "RBA Credit and Money statistics"
COMMODITY_PRICES = "RBA Index of Commodity Prices"
CASH_RATE_DECISION = "Statement by the Monetary Policy Board: Monetary Policy Decision"

HOUSING_CREDIT = "Housing Credit (MoM)"
PRIVATE_CREDIT_MOM = "Private Sector Credit (MoM)"
PRIVATE_CREDIT_YOY = "Private Sector Credit (YoY)"
COMMODITY_SDR_YOY = "Index of Commodity Prices (YoY, SDR)"
CASH_RATE_TARGET = "Cash Rate Target"

# Explicit public support contract. In particular, "Private Sector Credit" is the
# RBA table's "Total credit" row; no growth rate is derived from published levels.
SUPPORTED_INDICATORS = {
    FINANCIAL_AGGREGATES: frozenset({HOUSING_CREDIT, PRIVATE_CREDIT_MOM, PRIVATE_CREDIT_YOY}),
    COMMODITY_PRICES: frozenset({COMMODITY_SDR_YOY}),
    CASH_RATE_DECISION: frozenset({CASH_RATE_TARGET}),
}
EXCLUDED_SERIES = {
    FINANCIAL_AGGREGATES: (
        "Personal credit",
        "Business credit",
        "Broad money",
        "growth calculated from Financial Aggregates levels",
    ),
    COMMODITY_PRICES: (
        "Australian-dollar commodity-price changes",
        "monthly SDR changes",
        "bulk commodities at spot prices",
    ),
    CASH_RATE_DECISION: ("actual/interbank cash rate", "other interest-rate targets"),
}

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_DECISION_TITLES = frozenset(
    {
        CASH_RATE_DECISION,
        "Statement by the Reserve Bank Board: Monetary Policy Decision",
    }
)
_NUMERIC = r"[+-]?(?:\d+(?:\.\d+)?)"
_SDR_YEAR = re.compile(
    r"Over the past year, the index has (?P<direction>increased|decreased) by "
    rf"(?P<value>{_NUMERIC}) per cent in SDR terms(?=[.,;])"
)
_DECISION_PREFIX = r"^At its meeting today, the Board decided to "
_DECISION_PATTERNS = (
    (
        "unchanged",
        re.compile(
            _DECISION_PREFIX + r"(?:leave (?:the )?cash rate(?: target)? unchanged"
            r"|maintain (?:the )?cash rate(?: target)?)"
            rf" at (?P<target>{_NUMERIC}) per cent\b"
        ),
    ),
    (
        "increase",
        re.compile(
            _DECISION_PREFIX + r"(?:increase|raise) (?:the )?cash rate(?: target)?"
            rf"(?: by (?P<change>{_NUMERIC}) basis points?)?"
            rf" to (?P<target>{_NUMERIC}) per cent\b"
        ),
    ),
    (
        "lower",
        re.compile(
            _DECISION_PREFIX + r"(?:lower|reduce|cut) (?:the )?cash rate(?: target)?"
            rf"(?: by (?P<change>{_NUMERIC}) basis points?)?"
            rf" to (?P<target>{_NUMERIC}) per cent\b"
        ),
    ),
)
_ES_BALANCE_SUFFIX = re.compile(
    r"^ and (?:the )?(?:interest rate(?: paid)?|rate paid) on Exchange Settlement balances\b"
    r".*\.$"
)


def _month_label(period: date) -> str:
    return f"{_MONTHS[period.month - 1]} {period.year}"


def _short_month_label(period: date) -> str:
    return f"{_MONTHS[period.month - 1][:3]} {period.year % 100:02d}"


def _colspan(cell: Tag) -> int:
    raw = cell.get("colspan", 1)
    try:
        span = int(raw)
    except (TypeError, ValueError) as exc:
        raise CollectionFetchError("Financial Aggregates table has an invalid colspan") from exc
    if span < 1:
        raise CollectionFetchError("Financial Aggregates table has an invalid colspan")
    return span


def _expanded_cells(row: Tag) -> list[Tag]:
    cells: list[Tag] = []
    for cell in row.find_all(["th", "td"], recursive=False):
        cells.extend([cell] * _colspan(cell))
    return cells


@dataclass(frozen=True)
class _CreditRow:
    monthly: Decimal
    previous_monthly: Decimal
    year_ended: Decimal


@dataclass(frozen=True)
class _DecisionLink:
    title: str
    url: str
    published: date


@dataclass(frozen=True)
class _Decision:
    action: str
    target: Decimal
    change: Decimal | None = None


class _RBAAdapter:
    source_url = RBA_ROOT
    parser_version = "rba-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        self.publisher = PublisherClient(RBA_HOST, client=client)

    def _html(self, url: str) -> tuple[BeautifulSoup, HttpResponse]:
        return self.publisher.html(url)

    def _release_url(
        self,
        index_url: str,
        index: BeautifulSoup,
        label: str,
        path_prefix: str,
        *,
        required: bool,
    ) -> str | None:
        urls = set()
        for anchor in index.find_all("a", href=True):
            if text(anchor.get_text(" ")) != label:
                continue
            url = self.publisher.url(index_url, anchor["href"])
            if urlsplit(url).path.startswith(path_prefix):
                urls.add(url)
        if len(urls) == 1:
            return urls.pop()
        if urls:
            raise CollectionFetchError(f"ambiguous publisher links for {label}")
        if required:
            raise CollectionFetchError(f"publisher index has no release for {label}")
        return None

    @staticmethod
    def _validate_heading(page: BeautifulSoup, expected: str) -> None:
        headings = [h for h in page.find_all("h1") if text(h.get_text(" ")) == expected]
        if len(headings) != 1:
            raise CollectionFetchError(f"publisher page heading is not '{expected}'")

    @staticmethod
    def _page_date(page: BeautifulSoup) -> date:
        values = []
        for element in page.find_all("time", datetime=True):
            try:
                values.append(datetime.fromisoformat(element["datetime"]).date())
            except ValueError as exc:
                raise CollectionFetchError("publisher page has an invalid release date") from exc
        if len(set(values)) != 1:
            raise CollectionFetchError("publisher page has no unambiguous release date")
        return values[0]


class FinancialAggregatesAdapter(_RBAAdapter):
    """One atomic three-series update from one monthly Financial Aggregates page."""

    source_url = f"{RBA_ROOT}/statistics/frequency/fin-agg/"
    parser_version = "rba-financial-aggregates-v1"

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = _single_period(events, SUPPORTED_INDICATORS[FINANCIAL_AGGREGATES])
        index_url = f"{self.source_url}{period.year}/"
        index, index_response = self._html(index_url)
        current_url = self._release_url(
            index_url,
            index,
            _month_label(period),
            "/statistics/frequency/fin-agg/",
            required=True,
        )
        assert current_url is not None
        page, response = self._html(current_url)
        self._validate_heading(page, f"Financial Aggregates {_month_label(period)}")
        rows = _read_credit_table(page, period)
        responses = [index_response, response]

        previous_yoy: Decimal | None = None
        previous_url: str | None = None
        previous_note = "no prior reference-month release is indexed; previous left blank"
        if any(event.indicator.name == PRIVATE_CREDIT_YOY for event in events):
            previous_period = shift_month(period, -1)
            try:
                previous_index = index
                previous_index_url = index_url
                if previous_period.year != period.year:
                    previous_index_url = f"{self.source_url}{previous_period.year}/"
                    previous_index, previous_index_response = self._html(previous_index_url)
                    responses.append(previous_index_response)
                previous_url = self._release_url(
                    previous_index_url,
                    previous_index,
                    _month_label(previous_period),
                    "/statistics/frequency/fin-agg/",
                    required=False,
                )
                if previous_url is not None:
                    previous_page, previous_response = self._html(previous_url)
                    responses.append(previous_response)
                    self._validate_heading(
                        previous_page, f"Financial Aggregates {_month_label(previous_period)}"
                    )
                    previous_yoy = _read_credit_table(previous_page, previous_period)[
                        "Total credit"
                    ].year_ended
            except CollectionFetchError as exc:
                previous_yoy = None
                previous_note = (
                    f"prior release {previous_url or previous_index_url} unavailable ({exc}); "
                    "previous left blank"
                )
            else:
                if previous_url is not None:
                    previous_note = (
                        f"prior release {previous_url}, current-period Year-ended column"
                    )

        results = []
        for event in events:
            name = event.indicator.name
            if name == HOUSING_CREDIT:
                row_label = "– Housing"
                row = rows["- Housing"]
                actual = row.monthly
                previous = row.previous_monthly
                evidence_detail = f"Monthly {_short_month_label(period)}"
                previous_detail = (
                    f"the same page's Monthly {_short_month_label(shift_month(period, -1))} "
                    "column (as printed in the current release)"
                )
            elif name == PRIVATE_CREDIT_MOM:
                row_label = "Total credit"
                row = rows[row_label]
                actual = row.monthly
                previous = row.previous_monthly
                evidence_detail = f"Monthly {_short_month_label(period)}"
                previous_detail = (
                    f"the same page's Monthly {_short_month_label(shift_month(period, -1))} "
                    "column (as printed in the current release)"
                )
            else:
                row_label = "Total credit"
                actual = rows[row_label].year_ended
                previous = previous_yoy
                evidence_detail = f"Year-ended {_short_month_label(period)}"
                previous_detail = previous_note
            results.append(
                PublisherResult(
                    event.indicator,
                    period,
                    actual=actual,
                    previous=previous,
                    evidence=(
                        f"Current release: {current_url}; row '{row_label}', {evidence_detail}. "
                        f"Previous: {previous_detail}."
                    ),
                )
            )
        return SourceResult(
            results,
            current_url,
            retrieved_at(*responses),
            self.parser_version,
            notes=(
                "RBA Financial Aggregates percentage-change table. Private Sector Credit maps "
                "to 'Total credit'; Housing maps only to the en-dash '– Housing' row. No values "
                "are derived from levels. Prior-month monthly cells may incorporate revisions."
            ),
        )


class CommodityPricesAdapter(_RBAAdapter):
    """Read the headline year-ended SDR figure, never AUD/monthly/spot-price variants."""

    source_url = f"{RBA_ROOT}/statistics/frequency/commodity-prices/"
    parser_version = "rba-commodity-prices-v1"

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = _single_period(events, SUPPORTED_INDICATORS[COMMODITY_PRICES])
        if len(events) != 1:
            raise CollectionFetchError("Commodity Prices collection expects exactly one event")
        index_url = f"{self.source_url}{period.year}/"
        index, index_response = self._html(index_url)
        current_url = self._release_url(
            index_url,
            index,
            _month_label(period),
            "/statistics/frequency/commodity-prices/",
            required=True,
        )
        assert current_url is not None
        page, response = self._html(current_url)
        self._validate_heading(page, f"Index of Commodity Prices {_month_label(period)}")
        actual = _read_sdr_year(page)
        responses = [index_response, response]

        previous_period = shift_month(period, -1)
        previous_index = index
        previous_index_url = index_url
        previous_url = None
        previous = None
        previous_note = "No prior reference-month release is indexed; previous left blank."
        try:
            if previous_period.year != period.year:
                previous_index_url = f"{self.source_url}{previous_period.year}/"
                previous_index, previous_index_response = self._html(previous_index_url)
                responses.append(previous_index_response)
            previous_url = self._release_url(
                previous_index_url,
                previous_index,
                _month_label(previous_period),
                "/statistics/frequency/commodity-prices/",
                required=False,
            )
            if previous_url is not None:
                previous_page, previous_response = self._html(previous_url)
                responses.append(previous_response)
                self._validate_heading(
                    previous_page, f"Index of Commodity Prices {_month_label(previous_period)}"
                )
                previous = _read_sdr_year(previous_page)
        except CollectionFetchError as exc:
            previous = None
            previous_note = (
                f"Previous release {previous_url or previous_index_url} unavailable ({exc}); "
                "previous left blank."
            )
        else:
            if previous_url is not None:
                previous_note = (
                    f"Previous release: {previous_url}; its headline annual SDR sentence."
                )

        event = events[0]
        previous_evidence = previous_note
        return SourceResult(
            [
                PublisherResult(
                    event.indicator,
                    period,
                    actual=actual,
                    previous=previous,
                    evidence=(
                        f"Current release: {current_url}; unique 'Over the past year' headline "
                        f"sentence in SDR terms. {previous_evidence}"
                    ),
                )
            ],
            current_url,
            retrieved_at(*responses),
            self.parser_version,
            notes=(
                "Headline year-percentage change in SDR terms. Excludes Australian-dollar, "
                "monthly and spot-price bulk-commodity figures. 'decreased by' is stored negative."
            ),
        )


class CashRateAdapter(_RBAAdapter):
    """Discover dated decision statements and use the preceding statement for previous."""

    source_url = f"{RBA_ROOT}/media-releases/"
    parser_version = "rba-cash-rate-decision-v1"

    def collect(self, events: Sequence[Event]) -> SourceResult:
        if len(events) != 1 or events[0].indicator.name != CASH_RATE_TARGET:
            raise CollectionFetchError(
                "cash-rate collection expects exactly one Cash Rate Target event"
            )
        event = events[0]
        release_date = timezone.localtime(event.release_at).date()
        expected_period = date(release_date.year, release_date.month, 1)
        if event.reference_period != expected_period:
            raise CollectionFetchError("cash-rate reference period must contain the decision date")

        index_url = f"{self.source_url}{release_date.year}/"
        index, index_response = self._html(index_url)
        links = self._decision_links(index_url, index, release_date.year)
        current_candidates = [link for link in links if link.published == release_date]
        if len(current_candidates) != 1:
            raise CollectionFetchError(
                f"publisher index has no unambiguous monetary-policy decision for {release_date}"
            )
        current_link = current_candidates[0]
        page, response = self._html(current_link.url)
        responses = [index_response, response]
        self._validate_heading(page, f"Media Release {current_link.title}")
        if self._page_date(page) != release_date:
            raise CollectionFetchError("cash-rate statement date does not match its index entry")
        decision = _read_decision(page)

        previous: Decimal | None = None
        if decision.action == "unchanged":
            previous = decision.target
            previous_evidence = "the same statement explicitly leaves the target unchanged"
        else:
            previous_link, previous_responses, previous_note = self._previous_decision(
                links, current_link, release_date
            )
            responses.extend(previous_responses)
            if previous_link is None:
                previous_evidence = (
                    f"{previous_note or 'no preceding publisher decision is indexed'}; "
                    "previous left blank"
                )
            else:
                previous_url = previous_link.url
                try:
                    previous_page, previous_response = self._html(previous_url)
                    responses.append(previous_response)
                    self._validate_heading(previous_page, f"Media Release {previous_link.title}")
                    if self._page_date(previous_page) != previous_link.published:
                        raise CollectionFetchError(
                            "previous cash-rate statement date does not match"
                        )
                    previous_decision = _read_decision(previous_page)
                except CollectionFetchError as exc:
                    previous = None
                    previous_evidence = (
                        f"preceding publisher decision {previous_url} unavailable ({exc}); "
                        "previous left blank"
                    )
                else:
                    previous = previous_decision.target
                    self._check_transition(decision, previous)
                    previous_evidence = f"preceding publisher decision: {previous_url}"

        return SourceResult(
            [
                PublisherResult(
                    event.indicator,
                    event.reference_period,
                    actual=decision.target,
                    previous=previous,
                    evidence=(
                        f"Current decision: {current_link.url}; {decision.action} sentence. "
                        f"Previous: {previous_evidence}."
                    ),
                )
            ],
            current_link.url,
            retrieved_at(*responses),
            self.parser_version,
            notes=(
                "The target is parsed from the Board's primary decision sentence. Changed targets "
                "use the preceding publisher decision for previous and validate any printed "
                "basis-point change; unchanged statements supply actual and previous directly. "
                "Unavailable preceding evidence leaves previous blank."
            ),
        )

    @staticmethod
    def _check_transition(decision: _Decision, previous: Decimal) -> None:
        if decision.action == "increase":
            if decision.target <= previous:
                raise CollectionFetchError(
                    "cash-rate increase does not move above the preceding publisher target"
                )
        elif decision.action == "lower":
            if decision.target >= previous:
                raise CollectionFetchError(
                    "cash-rate reduction does not move below the preceding publisher target"
                )
        if decision.change is not None:
            implied_change = abs(decision.target - previous) * Decimal(100)
            if decision.change != implied_change:
                raise CollectionFetchError(
                    "cash-rate change does not reconcile with the preceding publisher decision"
                )

    def _decision_links(
        self, index_url: str, index: BeautifulSoup, year: int
    ) -> list[_DecisionLink]:
        links = []
        seen_urls = set()
        for anchor in index.find_all("a", href=True):
            title = text(anchor.get_text(" "))
            if title not in _DECISION_TITLES:
                continue
            article = anchor.find_parent("article")
            time_element = article.find("time", datetime=True) if article else None
            if time_element is None:
                raise CollectionFetchError("monetary-policy index entry has no publication date")
            try:
                published = datetime.fromisoformat(time_element["datetime"]).date()
            except ValueError as exc:
                raise CollectionFetchError("monetary-policy index date is invalid") from exc
            if published.year != year:
                raise CollectionFetchError("monetary-policy index entry is in the wrong year")
            url = self.publisher.url(index_url, anchor["href"])
            path = urlsplit(url).path
            if not path.startswith("/media-releases/") or not path.endswith(".html"):
                raise CollectionFetchError(
                    "monetary-policy decision link is not a media-release article"
                )
            if url in seen_urls:
                continue
            seen_urls.add(url)
            links.append(_DecisionLink(title, url, published))
        return links

    def _previous_decision(
        self,
        current_year_links: Sequence[_DecisionLink],
        current: _DecisionLink,
        release_date: date,
    ) -> tuple[_DecisionLink | None, list[HttpResponse], str]:
        earlier = [link for link in current_year_links if link.published < current.published]
        if earlier:
            return max(earlier, key=lambda link: link.published), [], ""
        index_url = f"{self.source_url}{release_date.year - 1}/"
        try:
            index, response = self._html(index_url)
            links = self._decision_links(index_url, index, release_date.year - 1)
        except CollectionFetchError as exc:
            return None, [], f"prior-year decision index unavailable ({exc})"
        earlier = [link for link in links if link.published < current.published]
        if not earlier:
            return None, [response], "no preceding publisher decision is indexed"
        return max(earlier, key=lambda link: link.published), [response], ""


def _single_period(events: Sequence[Event], supported: frozenset[str]) -> date:
    if not events:
        raise CollectionFetchError("publisher adapter received no events")
    identities = set()
    for event in events:
        name = event.indicator.name
        if name not in supported:
            raise CollectionFetchError("publisher adapter received an unsupported indicator")
        identity = (name, event.reference_period)
        if identity in identities:
            raise CollectionFetchError(
                f"duplicate requested result for {name} · {event.reference_period}"
            )
        identities.add(identity)
    periods = {event.reference_period for event in events}
    if len(periods) != 1:
        raise CollectionFetchError("publisher adapter received mixed reference periods")
    period = periods.pop()
    shift_month(period, 0)  # validates first-of-month identity without changing it
    return period


def _read_credit_table(page: BeautifulSoup, period: date) -> dict[str, _CreditRow]:
    tables = []
    for table in page.find_all("table"):
        caption = table.find("caption", recursive=False)
        if caption and text(caption.get_text(" ")) == "Financial Aggregates Percentage change":
            tables.append(table)
    if len(tables) != 1:
        raise CollectionFetchError("expected exactly one Financial Aggregates percentage table")
    table = tables[0]
    head = table.find("thead", recursive=False)
    body = table.find("tbody", recursive=False)
    if head is None or body is None:
        raise CollectionFetchError("Financial Aggregates table needs thead and tbody")
    group_rows = []
    for row in head.find_all("tr", recursive=False):
        labels = {text(cell.get_text(" ")) for cell in row.find_all("th", recursive=False)}
        if {"Monthly", "Year-ended"}.issubset(labels):
            group_rows.append(row)
    if len(group_rows) != 1:
        raise CollectionFetchError("Financial Aggregates monthly/year-ended headings are ambiguous")
    group_cells = _expanded_cells(group_rows[0])
    date_row = group_rows[0].find_next_sibling("tr")
    if date_row is None:
        raise CollectionFetchError("Financial Aggregates table has no column dates")
    date_cells = _expanded_cells(date_row)
    if len(group_cells) != len(date_cells):
        raise CollectionFetchError("Financial Aggregates column groups do not align with dates")
    observed = [
        (
            i,
            (text(group_cells[i].get_text(" ")), text(date_cells[i].get_text(" "))),
        )
        for i in range(len(group_cells))
        if text(group_cells[i].get_text(" "))
    ]
    expected = [
        ("Monthly", _short_month_label(shift_month(period, -1))),
        ("Monthly", _short_month_label(period)),
        ("Year-ended", _short_month_label(shift_month(period, -12))),
        ("Year-ended", _short_month_label(period)),
    ]
    if [pair for _position, pair in observed] != expected:
        raise CollectionFetchError(
            f"Financial Aggregates columns do not match {_month_label(period)}"
        )
    positions = {pair: position for position, pair in observed}

    rows = {}
    for row in body.find_all("tr", recursive=False):
        cells = _expanded_cells(row)
        if not cells or cells[0].name != "th":
            continue
        label = text(cells[0].get_text(" "))
        if label not in {"Total credit", "- Housing"}:
            continue
        if label in rows:
            raise CollectionFetchError(f"duplicate Financial Aggregates row '{label}'")
        if len(cells) != len(date_cells):
            raise CollectionFetchError(f"Financial Aggregates row '{label}' has misaligned cells")
        values = {
            pair: number(cells[position].get_text(" "), context=f"{label} {pair}")
            for pair, position in positions.items()
        }
        rows[label] = _CreditRow(
            monthly=values[expected[1]],
            previous_monthly=values[expected[0]],
            year_ended=values[expected[3]],
        )
    if set(rows) != {"Total credit", "- Housing"}:
        raise CollectionFetchError(
            "Financial Aggregates requires exact Total credit and – Housing rows"
        )
    return rows


def _read_sdr_year(page: BeautifulSoup) -> Decimal:
    matches = []
    for paragraph in page.find_all("p"):
        matches.extend(_SDR_YEAR.finditer(text(paragraph.get_text(" "))))
    if len(matches) != 1:
        raise CollectionFetchError("expected one headline year-ended SDR commodity-price figure")
    match = matches[0]
    value = number(match.group("value"), context="commodity prices annual SDR")
    if value < 0:
        raise CollectionFetchError(
            "commodity prices directional SDR magnitude must not be negative"
        )
    return -value if match.group("direction") == "decreased" else value


def _read_decision(page: BeautifulSoup) -> _Decision:
    matches = []
    prefix = "At its meeting today, the Board decided to"
    for paragraph in page.find_all("p"):
        paragraph_text = text(paragraph.get_text(" "))
        if not paragraph_text.startswith(prefix):
            continue
        for action, pattern in _DECISION_PATTERNS:
            match = pattern.match(paragraph_text)
            if match is None:
                continue
            rest = paragraph_text[match.end() :]
            if rest and not rest.startswith(".") and not _ES_BALANCE_SUFFIX.fullmatch(rest):
                raise CollectionFetchError(
                    "unrecognised clause after the primary cash-rate-target decision"
                )
            matches.append((action, match))
            break
        else:
            raise CollectionFetchError(
                "unrecognised primary Board cash-rate-target decision wording"
            )
    if len(matches) != 1:
        raise CollectionFetchError("expected one primary Board cash-rate-target decision sentence")
    action, match = matches[0]
    target = number(match.group("target"), context="cash rate target")
    if target < 0:
        raise CollectionFetchError("cash rate target must not be negative")
    raw_change = match.groupdict().get("change") if action != "unchanged" else None
    change = (
        number(raw_change, context="cash rate basis-point change")
        if raw_change is not None
        else None
    )
    if change is not None and change <= 0:
        raise CollectionFetchError("cash rate basis-point change must be positive")
    return _Decision(action, target, change)


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    """Register only the exact seeded RBA source-release groups and indicator names."""

    registrations = (
        (FINANCIAL_AGGREGATES, FinancialAggregatesAdapter(client=client)),
        (COMMODITY_PRICES, CommodityPricesAdapter(client=client)),
        (CASH_RATE_DECISION, CashRateAdapter(client=client)),
    )
    for source_release, adapter in registrations:
        registry.register(
            source="rba",
            source_release=source_release,
            indicators=SUPPORTED_INDICATORS[source_release],
            adapter=adapter,
        )
