"""Strict, source-faithful ABS HTML and time-series-workbook adapters.

Every registration names exact seeded indicators. A release page is validated before
any requested result is returned, and XLSX URLs are discovered on that page rather
than guessed. ``previous`` is the preceding observation in the same current source,
so publisher revisions are picked up without consulting third-party calendars.
"""

from __future__ import annotations

import io
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit

import openpyxl
from bs4 import BeautifulSoup, Tag

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient, HttpResponse
from ..models import Event, Indicator
from ..services import PublisherResult
from .base import PublisherClient, number, quarter_end, retrieved_at, shift_month, text

ABS_HOST = "www.abs.gov.au"
ABS_ROOT = f"https://{ABS_HOST}"

LABOUR_FORCE = "Labour Force, Australia"
CPI = "Consumer Price Index, Australia"
WPI = "Wage Price Index, Australia"
BUILDING_ACTIVITY = "Building Activity, Australia"
# The catalogue predates the publisher's 2026 title change to Expected Expenditure.
CAPEX = "Private New Capital Expenditure and Expected Investment, Australia"
BUSINESS_INDICATORS = "Business Indicators, Australia"
LENDING = "Lending indicators"
BALANCE_OF_PAYMENTS = "Balance of Payments and International Investment Position, Australia"
NATIONAL_ACCOUNTS = "Australian National Accounts: National Income, Expenditure and Product"
BUILDING_APPROVALS = "Building Approvals, Australia"
HOUSEHOLD_SPENDING = "Monthly Household Spending Indicator"
TRADE = "International Trade in Goods"


@dataclass(frozen=True)
class ReleaseSpec:
    """Public support metadata suitable for the maintainer's support matrix."""

    title: str
    path: str
    method: str
    series: dict[str, str]
    quarter_url: bool = False
    quarter_in_title: bool = False

    @property
    def latest_url(self) -> str:
        return f"{ABS_ROOT}{self.path}latest-release"


ABS_RELEASE_SPECS = {
    LABOUR_FORCE: ReleaseSpec(
        LABOUR_FORCE,
        "/statistics/labour/employment-and-unemployment/labour-force-australia/",
        "HTML direct signed SA changes; prior changes as first published",
        {
            "Employment Change": "Direct employed-total monthly change",
            "Full-Time Employment Change": "Direct full-time monthly change",
            "Part-Time Employment Change": "Direct part-time monthly change",
            "Unemployment Rate": "Unemployment rate; Percent; A84423050A",
            "Participation Rate": "Participation rate; Percent; A84423051C",
        },
    ),
    CPI: ReleaseSpec(
        CPI,
        "/statistics/economy/price-indexes-and-inflation/consumer-price-index-australia/",
        "XLSX Table 6 monthly and Appendix 1a direct quarterly SA analytical series",
        {
            "Consumer Price Index (MoM)": "Monthly original previous-period %; A130393722J",
            "Consumer Price Index (YoY)": "Monthly original corresponding-month %; A130393721F",
            "Consumer Price Index (Index)": "Monthly original Index Numbers; A130393720C",
            "Trimmed Mean CPI (MoM)": "Monthly SA previous-period %; A130400383T",
            "Trimmed Mean CPI (YoY)": "Monthly SA corresponding-month %; A130400382R",
            "Consumer Price Index (QoQ)": "Quarterly SA previous-period %; A3604507J",
            "Consumer Price Index (YoY, Quarterly)": "Quarterly SA annual %; A3604508K",
            "Trimmed Mean CPI (YoY, Quarterly)": "Quarterly SA annual %; A3604511X",
        },
    ),
    WPI: ReleaseSpec(
        WPI,
        "/statistics/economy/price-indexes-and-inflation/wage-price-index-australia/",
        "XLSX Table 1; hourly rates excluding bonuses; all sectors; SA",
        {
            "Wage Price Index (QoQ)": "All-sector quarterly %; A83895395V",
            "Wage Price Index (YoY)": "All-sector annual %; A83895396W",
        },
    ),
    BUILDING_ACTIVITY: ReleaseSpec(
        BUILDING_ACTIVITY,
        "/statistics/industry/building-and-construction/building-activity-australia/",
        "HTML total building work done; SA chain volume measures",
        {"Construction Work Done (QoQ)": "Total work done; key change and revised levels"},
    ),
    CAPEX: ReleaseSpec(
        "Private New Capital Expenditure and Expected Expenditure, Australia",
        "/statistics/economy/business-indicators/private-new-capital-expenditure-and-expected-expenditure-australia/",
        "HTML current-price SA quarter changes",
        {
            "Building Capital Expenditure (QoQ)": "Buildings and structures",
            "Plant, Machinery & Equipment Capital Expenditure (QoQ)": "Equipment and machinery",
            "Private Capital Expenditure (QoQ)": "Total new capital expenditure",
        },
    ),
    BUSINESS_INDICATORS: ReleaseSpec(
        BUSINESS_INDICATORS,
        "/statistics/economy/business-indicators/business-indicators-australia/",
        "HTML quarterly SA percentage-change time series",
        {
            "Company Gross Profits (QoQ)": "CGOP; Quarterly (%)",
            "Business Inventories (QoQ)": "Chain-volume inventories; Quarterly (%)",
        },
    ),
    LENDING: ReleaseSpec(
        LENDING,
        "/statistics/economy/finance/lending-indicators/",
        "HTML quarterly owner-occupier commitments; number; SA",
        {"New Owner-Occupier Loan Commitments (QoQ)": "Owner-occupier number change"},
        quarter_url=True,
        quarter_in_title=True,
    ),
    BALANCE_OF_PAYMENTS: ReleaseSpec(
        BALANCE_OF_PAYMENTS,
        "/statistics/economy/international-trade/balance-payments-and-international-investment-position-australia/",
        "HTML current-price SA current-account balance; $m",
        {"Current Account Balance": "Current and revised prior quarter"},
    ),
    NATIONAL_ACCOUNTS: ReleaseSpec(
        NATIONAL_ACCOUNTS,
        "/statistics/economy/national-accounts/australian-national-accounts-national-income-expenditure-and-product/",
        "HTML SA chain-volume measures; original GDP chain price index",
        {
            "Net Exports Contribution to GDP Growth (QoQ)": "Net trade; percentage points",
            "Gross Domestic Product (QoQ)": "GDP chain-volume SA quarterly %",
            "Gross Domestic Product (YoY)": "GDP chain-volume SA annual %",
            "GDP Capital Expenditure (QoQ)": "Total gross fixed capital formation; SA %",
            "GDP Chain Price Index (QoQ)": "Original key row, not the SA chart series",
            "GDP Final Consumption (QoQ)": "Total final consumption; SA %",
        },
    ),
    HOUSEHOLD_SPENDING: ReleaseSpec(
        HOUSEHOLD_SPENDING,
        "/statistics/economy/finance/monthly-household-spending-indicator/",
        "HTML current-price SA total household-spending series",
        {
            "Household Spending (MoM)": "Monthly (%)",
            "Household Spending (YoY)": "Through the year (%)",
        },
    ),
    TRADE: ReleaseSpec(
        TRADE,
        "/statistics/economy/international-trade/international-trade-goods/",
        "HTML goods only; SA; $m and monthly %",
        {
            "Balance on Goods": "Balance on goods; current and revised prior $m",
            "Exports of Goods (MoM)": "Goods credits; monthly %",
            "Imports of Goods (MoM)": "Goods debits; monthly %",
        },
    ),
}

SUPPORTED_INDICATORS = {
    source_release: frozenset(spec.series) for source_release, spec in ABS_RELEASE_SPECS.items()
}

_PRELIMINARY_EXCLUSION = (
    "Catalogue name requires preliminary status, but the ABS release does not label its "
    "seasonally adjusted estimates preliminary or final; fail closed rather than infer it "
    "from revisions."
)
EXCLUDED_INDICATORS = {
    BUILDING_APPROVALS: {
        "Dwelling Approvals (MoM, Preliminary)": _PRELIMINARY_EXCLUSION,
        "Dwelling Approvals (YoY, Preliminary)": _PRELIMINARY_EXCLUSION,
        "Private Sector House Approvals (MoM, Preliminary)": _PRELIMINARY_EXCLUSION,
    }
}


def _release_period(events: Sequence[Event], supported: frozenset[str]) -> date:
    if not events:
        raise CollectionFetchError("ABS adapter received no events")
    periods = set()
    identities = set()
    for event in events:
        name = event.indicator.name
        period = event.reference_period
        if name not in supported:
            raise CollectionFetchError(f"unsupported ABS indicator '{name}'")
        if (name, period) in identities:
            raise CollectionFetchError(f"duplicate requested ABS result for {name} · {period}")
        identities.add((name, period))
        if event.indicator.frequency == Indicator.Frequency.QUARTERLY:
            periods.add(quarter_end(period))
        elif event.indicator.frequency == Indicator.Frequency.MONTHLY:
            if period.day != 1:
                raise CollectionFetchError("monthly reference period must start on the first")
            periods.add(period)
        else:
            raise CollectionFetchError("ABS adapter only supports monthly and quarterly events")
    if len(periods) != 1:
        raise CollectionFetchError("events do not belong to one ABS publication period")
    return periods.pop()


def _previous_period(event: Event, release_period: date) -> date:
    months = -3 if event.indicator.frequency == Indicator.Frequency.QUARTERLY else -1
    return shift_month(release_period, months)


def _rounded(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _decimal(value: object, context: str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise CollectionFetchError(f"{context}: expected one numeric value")
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    return number(value, context=context)


def _growth(current: Decimal, earlier: Decimal, *, context: str) -> Decimal:
    if earlier <= 0:
        raise CollectionFetchError(f"{context}: growth base must be positive")
    return (current / earlier - Decimal(1)) * Decimal(100)


@dataclass(frozen=True)
class SeriesSpec:
    label: str
    basis: str
    unit: str
    data_type: str
    frequency: str
    collection_month: int
    series_id: str


@dataclass(frozen=True)
class WorkbookRule:
    series: SeriesSpec
    places: int = 1


def _series(
    label: str, basis: str, unit: str, data_type: str, frequency: str, month: int, sid: str
) -> SeriesSpec:
    return SeriesSpec(label, basis, unit, data_type, frequency, month, sid)


_CPI_MONTHLY_RULES = {
    "Consumer Price Index (MoM)": WorkbookRule(
        _series(
            "Percentage Change from Previous Period ;  All groups CPI ;  Australia ;",
            "Original",
            "Percent",
            "PERCENT",
            "Month",
            1,
            "A130393722J",
        )
    ),
    "Consumer Price Index (YoY)": WorkbookRule(
        _series(
            "Percentage Change from Corresponding Month of Previous Year ;  "
            "All groups CPI ;  Australia ;",
            "Original",
            "Percent",
            "PERCENT",
            "Month",
            1,
            "A130393721F",
        )
    ),
    "Consumer Price Index (Index)": WorkbookRule(
        _series(
            "Index Numbers ;  All groups CPI ;  Australia ;",
            "Original",
            "Index Numbers",
            "INDEX",
            "Month",
            1,
            "A130393720C",
        ),
        places=2,
    ),
    "Trimmed Mean CPI (MoM)": WorkbookRule(
        _series(
            "Percentage Change from Previous Period ;  Trimmed Mean ;  Australia ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Month",
            1,
            "A130400383T",
        )
    ),
    "Trimmed Mean CPI (YoY)": WorkbookRule(
        _series(
            "Percentage Change from Corresponding Month of Previous Year ;  "
            "Trimmed Mean ;  Australia ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Month",
            1,
            "A130400382R",
        )
    ),
}
_CPI_QUARTER_RULES = {
    "Consumer Price Index (QoQ)": WorkbookRule(
        _series(
            "Percentage Change from Previous Period ;  "
            "All groups CPI, seasonally adjusted ;  Australia ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Quarter",
            3,
            "A3604507J",
        )
    ),
    "Consumer Price Index (YoY, Quarterly)": WorkbookRule(
        _series(
            "Percentage Change from Corresponding Quarter of Previous Year ;  "
            "All groups CPI, seasonally adjusted ;  Australia ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Quarter",
            3,
            "A3604508K",
        )
    ),
    "Trimmed Mean CPI (YoY, Quarterly)": WorkbookRule(
        _series(
            "Percentage Change from Corresponding Quarter of Previous Year ;  "
            "Trimmed Mean ;  Australia ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Quarter",
            3,
            "A3604511X",
        )
    ),
}

_WPI_RULES = {
    "Wage Price Index (QoQ)": WorkbookRule(
        _series(
            "Percentage Change From Previous Quarter ;  Australia ;  "
            "Total hourly rates of pay excluding bonuses ;  Private and Public ;  All industries ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Quarter",
            3,
            "A83895395V",
        )
    ),
    "Wage Price Index (YoY)": WorkbookRule(
        _series(
            "Percentage Change From Corresponding Quarter of Previous Year ;  Australia ;  "
            "Total hourly rates of pay excluding bonuses ;  Private and Public ;  All industries ;",
            "Seasonally Adjusted",
            "Percent",
            "PERCENT",
            "Quarter",
            3,
            "A83895396W",
        )
    ),
}


class _ABSAdapter:
    spec: ReleaseSpec
    source_release: str
    parser_version = "abs-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        self.publisher = PublisherClient(ABS_HOST, client=client)
        self.source_url = self.spec.latest_url

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = _release_period(events, SUPPORTED_INDICATORS[self.source_release])
        url = self._release_url(period)
        page, response = self.publisher.html(url)
        self._validate_page(page, period)
        results, responses = self._parse(page, url, period, events)
        return SourceResult(
            results=results,
            source_url=url,
            retrieved_at=retrieved_at(response, *responses),
            parser_version=self.parser_version,
            notes=f"ABS {self.spec.title}; {self.spec.method}",
        )

    def _release_url(self, period: date) -> str:
        if self.spec.quarter_url:
            slug = f"{period.strftime('%b').lower()}-quarter-{period.year}"
        else:
            slug = f"{period.strftime('%b').lower()}-{period.year}"
        return f"{ABS_ROOT}{self.spec.path}{slug}"

    def _validate_page(self, page: BeautifulSoup, period: date) -> None:
        headings = [h for h in page.find_all("h1") if text(h.get_text(" ")) == self.spec.title]
        if len(headings) != 1:
            raise CollectionFetchError(f"ABS page heading is not '{self.spec.title}'")
        month = period.strftime("%B")
        expected = (
            f"{month} Quarter {period.year}"
            if self.spec.quarter_in_title
            else f"{month} {period.year}"
        )
        title = text(page.title.get_text(" ") if page.title else "")
        if f"{self.spec.title}, {expected}" not in title:
            raise CollectionFetchError(f"ABS page title does not identify {expected}")

    def _download(
        self, page: BeautifulSoup, page_url: str, filename: str, label: str
    ) -> tuple[list[tuple], HttpResponse, str]:
        expected_path = f"{urlsplit(page_url).path}/{filename}"
        links = []
        for anchor in page.find_all("a", href=True):
            # Ignore unrelated external navigation before publisher-host validation.
            try:
                href_path = urlsplit(anchor["href"]).path
            except ValueError:
                continue
            if href_path.rpartition("/")[2] != filename:
                continue
            url = self.publisher.url(page_url, anchor["href"])
            if urlsplit(url).path != expected_path:
                raise CollectionFetchError(f"ABS download path mismatch for {filename}")
            container = anchor
            for _ in range(3):
                if container.parent is not None:
                    container = container.parent
            if label.casefold() not in text(container.get_text(" ")).casefold():
                raise CollectionFetchError(f"ABS download label mismatch for {filename}")
            links.append(url)
        if len(links) != 1:
            raise CollectionFetchError(f"expected one discovered ABS download link for {filename}")
        url = links[0]
        response = self.publisher.get(url)
        workbook = None
        try:
            workbook = openpyxl.load_workbook(
                io.BytesIO(response.body), read_only=True, data_only=True
            )
            if "Data1" not in workbook.sheetnames:
                raise CollectionFetchError(f"ABS workbook {filename} has no Data1 sheet")
            rows = list(workbook["Data1"].iter_rows(values_only=True))
        except CollectionFetchError:
            raise
        except Exception as exc:
            raise CollectionFetchError(
                f"ABS download {filename} is not a readable XLSX workbook"
            ) from exc
        finally:
            if workbook is not None:
                workbook.close()
        if len(rows) < 11:
            raise CollectionFetchError(f"ABS workbook {filename} has an incomplete Data1 sheet")
        return rows, response, url

    def _parse(
        self, page: BeautifulSoup, url: str, period: date, events: Sequence[Event]
    ) -> tuple[list[PublisherResult], list[HttpResponse]]:
        raise NotImplementedError


def _series_column(rows: list[tuple], spec: SeriesSpec) -> int:
    metadata = (
        (1, spec.unit),
        (2, spec.basis),
        (3, spec.data_type),
        (4, spec.frequency),
        (5, spec.collection_month),
        (9, spec.series_id),
    )
    matches = []
    for column, value in enumerate(rows[0]):
        if text(value) != text(spec.label):
            continue
        matched = True
        for row_index, expected in metadata:
            if column >= len(rows[row_index]):
                matched = False
                break
            actual = rows[row_index][column]
            if isinstance(expected, str):
                same = text(actual) == text(expected)
            else:
                same = actual == expected
            if not same:
                matched = False
                break
        if matched:
            matches.append(column)
    if len(matches) != 1:
        raise CollectionFetchError(
            f"expected one XLSX series matching label/unit/basis/frequency/ID '{spec.series_id}'"
        )
    return matches[0]


def _workbook_observations(
    rows: list[tuple], spec: SeriesSpec, periods: Sequence[date]
) -> list[Decimal]:
    column = _series_column(rows, spec)
    observations = {}
    for row in rows[10:]:
        if not row:
            continue
        raw_period = row[0]
        if isinstance(raw_period, datetime):
            period = raw_period.date()
        elif isinstance(raw_period, date):
            period = raw_period
        else:
            continue
        if period in periods:
            if period in observations:
                raise CollectionFetchError(f"duplicate XLSX observations for {period}")
            if column >= len(row):
                raise CollectionFetchError(
                    f"missing XLSX observation for {spec.series_id} · {period}"
                )
            observations[period] = _decimal(row[column], f"{spec.series_id} · {period}")
    missing = [period for period in periods if period not in observations]
    if missing:
        raise CollectionFetchError(f"missing XLSX periods for {spec.series_id}: {missing}")
    return [observations[period] for period in periods]


def _direct_workbook_pair(
    rows: list[tuple], rule: WorkbookRule, current: date, previous: date
) -> tuple[Decimal, Decimal]:
    actual, prior = _workbook_observations(rows, rule.series, (current, previous))
    return _rounded(actual, rule.places), _rounded(prior, rule.places)


def _result(
    event: Event, pair: tuple[Decimal | None, Decimal | None], evidence: str
) -> PublisherResult:
    return PublisherResult(
        indicator=event.indicator.name,
        reference_period=event.reference_period,
        actual=pair[0],
        previous=pair[1],
        evidence=evidence,
    )


class SingleWorkbookAdapter(_ABSAdapter):
    filename: str
    download_label: str
    rules: dict[str, WorkbookRule]

    def _parse(self, page: BeautifulSoup, url: str, period: date, events: Sequence[Event]):
        rows, response, download_url = self._download(page, url, self.filename, self.download_label)
        results = []
        for event in events:
            rule = self.rules[event.indicator.name]
            previous = _previous_period(event, period)
            pair = _direct_workbook_pair(rows, rule, period, previous)
            operation = "direct published series"
            evidence = (
                f"{download_url} — Data1 {rule.series.series_id}; {rule.series.basis}; "
                f"{rule.series.unit}; {operation}"
            )
            results.append(_result(event, pair, evidence))
        return results, [response]


@dataclass(frozen=True)
class _EmploymentChanges:
    total: Decimal
    full_time: Decimal | None = None
    part_time: Decimal | None = None
    narrative_matched: bool = False


class LabourForceAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[LABOUR_FORCE]
    source_release = LABOUR_FORCE
    parser_version = "abs-labour-force-html-v2"
    _EMPLOYMENT_NAMES = {
        "Employment Change",
        "Full-Time Employment Change",
        "Part-Time Employment Change",
    }

    @staticmethod
    def _employment_changes(page: BeautifulSoup, period: date) -> _EmploymentChanges:
        caption = "Key statistics - Seasonally adjusted"
        table = _table(page, caption)
        _period_header(table, period)
        _period_header(table, shift_month(period, -1))
        row, label_index = _row(table, "Employed people")
        header = table.find_all("tr")
        if not header:
            raise CollectionFetchError("Labour Force key statistics table has no header")
        columns = [
            index for index, value in enumerate(_cells(header[0])) if value == "Monthly change"
        ]
        if len(columns) != 1:
            raise CollectionFetchError("expected one Labour Force Monthly change column")
        total = _at(row, label_index + columns[0], "Employed people monthly change") / Decimal(1000)
        month = period.strftime("%B")
        paragraphs = [
            value
            for paragraph in page.find_all("p")
            if (value := text(paragraph.get_text(" "))).startswith(
                f"In {month} {period.year}, employment "
            )
        ]
        if not paragraphs:
            # Older releases did not publish the split narrative on this page.
            # The key table still carries the unambiguous seasonally adjusted total.
            return _EmploymentChanges(total)
        if len(paragraphs) != 1:
            raise CollectionFetchError(
                "expected one direct Labour Force employment-change sentence"
            )
        match = re.fullmatch(
            rf"In {month} {period.year}, employment (increased|decreased) by "
            r"([\d,]+) people \([^)]*\) to [\d,]+ people in seasonally adjusted terms\. "
            r"Full-time employment (increased|decreased) by ([\d,]+) to [\d,]+ people, "
            r"and part-time employment (increased|decreased) by ([\d,]+) to [\d,]+ people\.",
            paragraphs[0],
        )
        if match is None:
            # Keep the directly published key-table total; split values stay
            # unavailable so a requested full-time/part-time result fails closed.
            return _EmploymentChanges(total)

        def signed(direction: str, raw: str, label: str) -> Decimal:
            value = number(raw, context=label) / Decimal(1000)
            return value if direction == "increased" else -value

        sentence_total = signed(match.group(1), match.group(2), "employment sentence")
        if sentence_total != total:
            raise CollectionFetchError("Labour Force key change and employment sentence disagree")
        full_time = signed(match.group(3), match.group(4), "full-time employment sentence")
        part_time = signed(match.group(5), match.group(6), "part-time employment sentence")
        if abs(full_time + part_time - total) > Decimal("0.1"):
            raise CollectionFetchError(
                "Labour Force full-time and part-time changes do not sum to employment change"
            )
        return _EmploymentChanges(total, full_time, part_time, narrative_matched=True)

    def _parse(self, page, url, period, events):
        responses = []
        current = None
        requested_employment = {
            event.indicator.name
            for event in events
            if event.indicator.name in self._EMPLOYMENT_NAMES
        }
        if requested_employment:
            current = self._employment_changes(page, period)
            if {
                "Full-Time Employment Change",
                "Part-Time Employment Change",
            } & requested_employment and None in (current.full_time, current.part_time):
                raise CollectionFetchError(
                    "Labour Force page does not expose full-time/part-time changes"
                )

        previous_url = self._release_url(shift_month(period, -1))
        previous = None
        previous_error = None
        if requested_employment:
            try:
                previous_page, previous_response = self.publisher.html(previous_url)
                responses.append(previous_response)
                self._validate_page(previous_page, shift_month(period, -1))
                previous = self._employment_changes(previous_page, shift_month(period, -1))
            except CollectionFetchError as exc:
                previous_error = str(exc)

        results = []
        for event in events:
            name = event.indicator.name
            if name in self._EMPLOYMENT_NAMES:
                assert current is not None
                actual = {
                    "Employment Change": current.total,
                    "Full-Time Employment Change": current.full_time,
                    "Part-Time Employment Change": current.part_time,
                }[name]
                if actual is None:
                    raise CollectionFetchError(f"Labour Force page does not expose '{name}'")
                previous_value = None
                if previous is not None:
                    previous_value = {
                        "Employment Change": previous.total,
                        "Full-Time Employment Change": previous.full_time,
                        "Part-Time Employment Change": previous.part_time,
                    }[name]
                if previous is None:
                    previous_evidence = (
                        f"prior release {previous_url} unavailable ({previous_error}); "
                        "previous left blank"
                    )
                elif previous_value is None:
                    previous_evidence = (
                        f"prior release {previous_url} did not print this split; "
                        "previous left blank"
                    )
                else:
                    previous_evidence = (
                        f"prior release {previous_url}; prior month as first published"
                    )
                current_evidence = (
                    f"{url} — Key statistics - Seasonally adjusted monthly change"
                    + (
                        " cross-checked to direct signed narrative"
                        if current.narrative_matched
                        else ""
                    )
                )
                pair = actual, previous_value
                evidence = (
                    f"{current_evidence}; persons converted explicitly to 000. "
                    f"Previous: {previous_evidence}."
                )
            else:
                pair = _key_pair(
                    page,
                    "Key statistics - Seasonally adjusted",
                    "Unemployment rate" if name == "Unemployment Rate" else "Participation rate",
                    period,
                    shift_month(period, -1),
                )
                evidence = (
                    f"{url} — Key statistics - Seasonally adjusted; current and prior Percent"
                )
            results.append(_result(event, pair, evidence))
        return results, responses


class WagePriceIndexAdapter(SingleWorkbookAdapter):
    spec = ABS_RELEASE_SPECS[WPI]
    source_release = WPI
    parser_version = "abs-wage-price-index-xlsx-v1"
    filename = "634501.xlsx"
    download_label = "Table 1. Total hourly rates of pay excluding bonuses"
    rules = _WPI_RULES


class CPIAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[CPI]
    source_release = CPI
    parser_version = "abs-cpi-xlsx-v1"

    def _parse(self, page: BeautifulSoup, url: str, period: date, events: Sequence[Event]):
        results = []
        responses = []
        monthly = [event for event in events if event.indicator.name in _CPI_MONTHLY_RULES]
        if monthly:
            rows, response, download_url = self._download(
                page, url, "640106.xlsx", "TABLE 6. CPI: Analytical Series"
            )
            responses.append(response)
            for event in monthly:
                rule = _CPI_MONTHLY_RULES[event.indicator.name]
                pair = _direct_workbook_pair(rows, rule, period, shift_month(period, -1))
                results.append(
                    _result(
                        event,
                        pair,
                        f"{download_url} — Data1 {rule.series.series_id}; "
                        f"{rule.series.basis}; {rule.series.unit}; Month",
                    )
                )
        quarterly = [
            event for event in events if event.indicator.frequency == Indicator.Frequency.QUARTERLY
        ]
        if quarterly:
            rows, response, download_url = self._download(
                page, url, "64010Appendix1a.xlsx", "APPENDIX 1a. CPI: Quarterly Analytical Series"
            )
            responses.append(response)
            for event in quarterly:
                rule = _CPI_QUARTER_RULES[event.indicator.name]
                pair = _direct_workbook_pair(rows, rule, period, shift_month(period, -3))
                evidence = (
                    f"{download_url} — Data1 {rule.series.series_id}; Seasonally Adjusted; "
                    "Percent; Quarter; direct analytical series"
                )
                results.append(_result(event, pair, evidence))
        return results, responses


# ---- Exact HTML table primitives -------------------------------------------------

_FOOTNOTE = re.compile(r"\s*\([a-z]\)", re.IGNORECASE)


def _strip_footnotes(value: object) -> str:
    """Normalize a publisher label while ignoring ABS footnote markers like '(a)'."""
    return text(_FOOTNOTE.sub("", text(value)))


def _table(page: BeautifulSoup, caption: str, *, required_row: str | None = None) -> Tag:
    tables = page.find_all("table")
    exact = [
        table
        for table in tables
        if table.find("caption") and text(table.find("caption").get_text(" ")) == caption
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise CollectionFetchError(f"expected one ABS table captioned '{caption}'")
    # ABS can change footnote markers. Prefer exact matches above so a table
    # without a footnote marker cannot shadow the intended captioned table.
    wanted = _strip_footnotes(caption)
    matches = [
        table
        for table in tables
        if table.find("caption") and _strip_footnotes(table.find("caption").get_text(" ")) == wanted
    ]
    if len(matches) > 1 and required_row is not None:
        wanted_row = _strip_footnotes(required_row)
        matches = [
            table
            for table in matches
            if any(
                _strip_footnotes(cell.get_text(" ")) == wanted_row
                for row in table.find_all("tr")
                for cell in row.find_all(["th", "td"], recursive=False)
            )
        ]
    if len(matches) != 1:
        raise CollectionFetchError(f"expected one ABS table captioned '{caption}'")
    return matches[0]


def _cells(row: Tag) -> list[str]:
    return [text(cell.get_text(" ")) for cell in row.find_all(["th", "td"], recursive=False)]


def _row(table: Tag, label: str) -> tuple[list[str], int]:
    rows = [(_cells(row), row) for row in table.find_all("tr")]
    exact = []
    for cells, _row_tag in rows:
        for index, value in enumerate(cells):
            if value == label:
                exact.append((cells, index))
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise CollectionFetchError(f"expected one ABS row labelled '{label}'")
    wanted = _strip_footnotes(label)
    matches = []
    for cells, _row_tag in rows:
        for index, value in enumerate(cells):
            if _strip_footnotes(value) == wanted:
                matches.append((cells, index))
    if len(matches) != 1:
        raise CollectionFetchError(f"expected one ABS row labelled '{label}'")
    return matches[0]


def _scoped_row(table: Tag, label: str, *, section: str, end_section: str) -> tuple[list[str], int]:
    """Read a repeated key label only inside an explicit seasonal-basis section."""
    rows = table.find_all("tr")
    cells = [_cells(row) for row in rows]
    wanted_section = _strip_footnotes(section)
    wanted_end = _strip_footnotes(end_section)
    starts = [
        index
        for index, row in enumerate(cells)
        if any(_strip_footnotes(value) == wanted_section for value in row)
    ]
    ends = [
        index
        for index, row in enumerate(cells)
        if any(_strip_footnotes(value) == wanted_end for value in row)
    ]
    if len(starts) != 1 or len(ends) != 1 or ends[0] <= starts[0]:
        raise CollectionFetchError(f"ABS table has no unambiguous '{section}' section")
    wanted_label = _strip_footnotes(label)
    matches = []
    for row in cells[starts[0] + 1 : ends[0]]:
        for index, value in enumerate(row):
            if _strip_footnotes(value) == wanted_label:
                matches.append((row, index))
    if len(matches) != 1:
        raise CollectionFetchError(f"expected one ABS row labelled '{label}' within '{section}'")
    return matches[0]


def _parse_period(value: object) -> date | None:
    raw = text(value)
    raw = re.sub(r"\s+qtr\s+", " ", raw, flags=re.IGNORECASE)
    for fmt in ("%b-%y", "%b-%Y", "%b %y", "%b %Y"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        return parsed.replace(day=1)
    return None


def _header_period(value: object) -> date | None:
    without_units = re.sub(r"\s*\([^)]*\)", "", text(value)).strip()
    return _parse_period(without_units)


def _period_header(table: Tag, period: date, *, unit: str | None = None) -> int:
    rows = table.find_all("tr")
    if not rows:
        raise CollectionFetchError("ABS table has no header row")
    header = _cells(rows[0])
    matches = [
        index
        for index, value in enumerate(header)
        if _header_period(value) == period and (unit is None or f"({unit})" in text(value))
    ]
    if len(matches) != 1:
        suffix = f" with unit ({unit})" if unit is not None else ""
        raise CollectionFetchError(f"expected one ABS column for {period}{suffix}")
    return matches[0]


def _range_header(table: Tag, earlier: date, current: date, *, percentage: bool = False) -> int:
    matches = []
    for index, value in enumerate(_cells(table.find_all("tr")[0])):
        if percentage and not value.endswith("(%)"):
            continue
        cleaned = re.sub(r"%\s*change", "", value, flags=re.IGNORECASE)
        cleaned = re.sub(r"\([^)]*\)", "", cleaned).strip()
        parts = cleaned.split(" to ")
        if len(parts) == 2 and (_parse_period(parts[0]), _parse_period(parts[1])) == (
            earlier,
            current,
        ):
            matches.append(index)
    if len(matches) != 1:
        raise CollectionFetchError(f"expected one ABS change column for {earlier} to {current}")
    return matches[0]


def _at(row: list[str], index: int, context: str) -> Decimal:
    if index >= len(row):
        raise CollectionFetchError(f"{context}: missing table cell")
    return number(row[index], context=context)


def _time_series_observations(
    table: Tag, column: str | Sequence[str], periods: Sequence[date]
) -> list[Decimal]:
    header_rows = table.find_all("tr")
    if not header_rows:
        raise CollectionFetchError("ABS time series has no header")
    aliases = {text(alias) for alias in ((column,) if isinstance(column, str) else column)}
    columns = [
        index for index, value in enumerate(_cells(header_rows[0])) if text(value) in aliases
    ]
    if len(columns) != 1:
        label = next(iter(aliases)) if len(aliases) == 1 else " / ".join(sorted(aliases))
        raise CollectionFetchError(f"expected one ABS time-series column '{label}'")
    index = columns[0]
    values = {}
    for row in header_rows[1:]:
        cells = _cells(row)
        if not cells:
            continue
        period = _parse_period(cells[0])
        if period in periods:
            if period in values:
                raise CollectionFetchError(f"duplicate ABS HTML observations for {period}")
            values[period] = _at(cells, index, f"{column} · {period}")
    missing = [period for period in periods if period not in values]
    if missing:
        raise CollectionFetchError(f"missing ABS HTML periods for '{column}': {missing}")
    return [values[period] for period in periods]


def _time_series_pair(
    page: BeautifulSoup,
    caption: str,
    column: str | Sequence[str],
    current: date,
    previous: date,
) -> tuple[Decimal, Decimal]:
    table = _table(page, caption)
    actual, prior = _time_series_observations(table, column, (current, previous))
    return actual, prior


def _current_change(
    page: BeautifulSoup,
    caption: str,
    label: str,
    current: date,
    previous: date,
    *,
    section: str | None = None,
    end_section: str | None = None,
) -> Decimal:
    table = _table(page, caption, required_row=label)
    column = _range_header(table, previous, current)
    header = _cells(table.find_all("tr")[0])[column]
    if "%" not in header:
        raise CollectionFetchError(f"ABS change column is not a percentage for '{label}'")
    if (section is None) != (end_section is None):
        raise CollectionFetchError("ABS scoped row selection needs both section boundaries")
    if section is not None and end_section is not None:
        row, label_index = _scoped_row(table, label, section=section, end_section=end_section)
    else:
        row, label_index = _row(table, label)
    # Key tables put current level immediately before current-period change; use
    # the validated range column, allowing for hierarchical row-label cells.
    return _at(row, label_index + column, f"{caption} · {label} · current change")


def _level_growth_pair(
    page: BeautifulSoup, caption: str, column: str, current: date, previous: date
) -> tuple[Decimal, Decimal]:
    table = _table(page, caption)
    two_back = shift_month(previous, -3 if "qtr" in text(table).lower() else -1)
    # Quarter labels in fixtures/releases do not always retain the word qtr. The
    # caller's periods are three months apart, so infer only that explicit cadence.
    if (current.year * 12 + current.month) - (previous.year * 12 + previous.month) == 3:
        two_back = shift_month(previous, -3)
    current_value, previous_value, earlier = _time_series_observations(
        table, column, (current, previous, two_back)
    )
    actual = _rounded(_growth(current_value, previous_value, context=caption), 1)
    prior = _rounded(_growth(previous_value, earlier, context=caption), 1)
    return actual, prior


def _checked_growth(
    page: BeautifulSoup,
    key_caption: str,
    key_label: str,
    series_caption: str,
    series_column: str,
    current: date,
    previous: date,
    *,
    key_section: str | None = None,
    key_end_section: str | None = None,
) -> tuple[Decimal, Decimal]:
    published = _current_change(
        page,
        key_caption,
        key_label,
        current,
        previous,
        section=key_section,
        end_section=key_end_section,
    )
    calculated, prior = _level_growth_pair(page, series_caption, series_column, current, previous)
    if published != calculated:
        raise CollectionFetchError(
            f"ABS key change and published-level difference disagree for '{key_label}'"
        )
    return published, prior


def _key_pair(
    page: BeautifulSoup,
    caption: str,
    label: str,
    current: date,
    previous: date,
    *,
    unit: str | None = None,
) -> tuple[Decimal, Decimal]:
    table = _table(page, caption, required_row=label)
    current_column = _period_header(table, current, unit=unit)
    previous_column = _period_header(table, previous, unit=unit)
    row, label_index = _row(table, label)
    return (
        _at(row, label_index + current_column, f"{caption} · {label} · current"),
        _at(row, label_index + previous_column, f"{caption} · {label} · previous"),
    )


def _change_history_pair(
    page: BeautifulSoup, caption: str, label: str, current: date, previous: date
) -> tuple[Decimal, Decimal]:
    table = _table(page, caption, required_row=label)
    current_column = _range_header(table, previous, current)
    two_back = shift_month(previous, -3 if (current.month - previous.month) % 12 == 3 else -1)
    previous_column = _range_header(table, two_back, previous)
    row, label_index = _row(table, label)
    return (
        _at(row, label_index + current_column, f"{caption} · {label} · current"),
        _at(row, label_index + previous_column, f"{caption} · {label} · previous"),
    )


class BuildingActivityAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[BUILDING_ACTIVITY]
    source_release = BUILDING_ACTIVITY
    parser_version = "abs-building-activity-html-v1"

    def _parse(self, page, url, period, events):
        previous = shift_month(period, -3)
        pair = _checked_growth(
            page,
            "Value of work done, seasonally adjusted chain volume measures (a)",
            "Total value of work done",
            "Value of work done, total building, chain volume measures",
            "Seasonally adjusted ($m)",
            period,
            previous,
        )
        return [
            _result(
                event,
                pair,
                "Key seasonally adjusted chain-volume %; prior % from Table 13 SA $m levels",
            )
            for event in events
        ], []


class CapexAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[CAPEX]
    source_release = CAPEX
    parser_version = "abs-capex-html-v1"
    rules = {
        "Building Capital Expenditure (QoQ)": (
            "Buildings and structures",
            "Buildings and structures",
        ),
        "Plant, Machinery & Equipment Capital Expenditure (QoQ)": (
            "Equipment, plant and machinery",
            "Equipment and machinery",
        ),
        "Private Capital Expenditure (QoQ)": (
            "Total new capital expenditure",
            "Total new capital expenditure",
        ),
    }

    def _parse(self, page, url, period, events):
        previous = shift_month(period, -3)
        results = []
        for event in events:
            key_label, series_caption = self.rules[event.indicator.name]
            pair = _checked_growth(
                page,
                "Key data items",
                key_label,
                series_caption,
                "Seasonally adjusted ($m)",
                period,
                previous,
                key_section="Seasonally adjusted",
                key_end_section="Trend",
            )
            results.append(
                _result(
                    event,
                    pair,
                    f"Key data items / {series_caption}; Seasonally adjusted ($m); quarter %",
                )
            )
        return results, []


class TimeSeriesAdapter(_ABSAdapter):
    rules: dict[str, tuple[str, str]]

    def _parse(self, page, url, period, events):
        results = []
        for event in events:
            caption, column = self.rules[event.indicator.name]
            previous = _previous_period(event, period)
            pair = _time_series_pair(page, caption, column, period, previous)
            results.append(
                _result(
                    event,
                    pair,
                    f"HTML table '{caption}', column '{column}', "
                    "current and revised prior observations",
                )
            )
        return results, []


class BusinessIndicatorsAdapter(TimeSeriesAdapter):
    spec = ABS_RELEASE_SPECS[BUSINESS_INDICATORS]
    source_release = BUSINESS_INDICATORS
    parser_version = "abs-business-indicators-html-v1"
    rules = {
        "Company Gross Profits (QoQ)": ("CGOP, seasonally adjusted", "Quarterly (%)"),
        "Business Inventories (QoQ)": ("Inventories, seasonally adjusted", "Quarterly (%)"),
    }


class HouseholdSpendingAdapter(TimeSeriesAdapter):
    spec = ABS_RELEASE_SPECS[HOUSEHOLD_SPENDING]
    source_release = HOUSEHOLD_SPENDING
    parser_version = "abs-household-spending-html-v1"
    rules = {
        "Household Spending (MoM)": (
            "Household spending, current price, seasonally adjusted estimate",
            "Monthly (%)",
        ),
        "Household Spending (YoY)": (
            "Household spending, current price, seasonally adjusted estimate",
            "Through the year (%)",
        ),
    }


class LendingAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[LENDING]
    source_release = LENDING
    parser_version = "abs-lending-html-v1"

    def _parse(self, page, url, period, events):
        previous = shift_month(period, -3)
        pair = _checked_growth(
            page,
            "Number of new loan commitments for dwellings (a), seasonally adjusted, Australia",
            "Owner occupier",
            "Number of new loan commitments for dwellings (a), "
            "seasonally adjusted and trend, Australia",
            "Owner occupier (seasadj) (no.)",
            period,
            previous,
        )
        return [
            _result(
                event,
                pair,
                "Quarterly owner-occupier commitments; SA; prior % from revised counts",
            )
            for event in events
        ], []


class BalanceOfPaymentsAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[BALANCE_OF_PAYMENTS]
    source_release = BALANCE_OF_PAYMENTS
    parser_version = "abs-balance-payments-html-v1"

    def _parse(self, page, url, period, events):
        pair = _key_pair(
            page,
            "Key figures ($m)",
            "Balance on current account (a)",
            period,
            shift_month(period, -3),
        )
        return [
            _result(
                event,
                pair,
                "HTML Key figures ($m), Balance on current account (a); "
                "current and revised prior quarter",
            )
            for event in events
        ], []


class NationalAccountsAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[NATIONAL_ACCOUNTS]
    source_release = NATIONAL_ACCOUNTS
    parser_version = "abs-national-accounts-html-v1"

    def _parse(self, page, url, period, events):
        previous = shift_month(period, -3)
        results = []
        for event in events:
            name = event.indicator.name
            if name in {"Gross Domestic Product (QoQ)", "Gross Domestic Product (YoY)"}:
                column = (
                    "Quarterly growth (%)"
                    if name.endswith("(QoQ)")
                    else ("Through the year (%)", "Through the year growth (%)")
                )
                pair = _time_series_pair(
                    page,
                    "Gross domestic product, chain volume measures, seasonally adjusted",
                    column,
                    period,
                    previous,
                )
                evidence_column = (
                    "Quarterly growth (%)"
                    if name.endswith("(QoQ)")
                    else "Through the year (%) / Through the year growth (%)"
                )
                evidence = f"GDP chain-volume SA time series; {evidence_column}"
            elif name == "Net Exports Contribution to GDP Growth (QoQ)":
                pair = _time_series_pair(
                    page,
                    "Net trade contribution to quarterly growth in GDP, "
                    "chain volume measures, seasonally adjusted",
                    "Net trade (ppt)",
                    period,
                    previous,
                )
                evidence = "Net trade contribution to GDP; chain-volume SA; percentage points"
            elif name == "GDP Chain Price Index (QoQ)":
                pair = _change_history_pair(
                    page,
                    f"{period.strftime('%B')} quarter key figures, percentage changes (a)",
                    "GDP chain price index (original)",
                    period,
                    previous,
                )
                evidence = "Key figures; explicit original GDP chain price index; quarter %"
            else:
                label = (
                    "Total gross fixed capital formation"
                    if name == "GDP Capital Expenditure (QoQ)"
                    else "Total final consumption expenditure"
                )
                pair = _change_history_pair(
                    page,
                    "Expenditure on GDP, percentage changes (a)",
                    label,
                    period,
                    previous,
                )
                evidence = f"Expenditure on GDP; {label}; chain-volume SA; quarter %"
            results.append(_result(event, pair, evidence))
        return results, []


class TradeAdapter(_ABSAdapter):
    spec = ABS_RELEASE_SPECS[TRADE]
    source_release = TRADE
    parser_version = "abs-trade-html-v1"

    def _parse(self, page, url, period, events):
        previous = shift_month(period, -1)
        two_back = shift_month(period, -2)
        caption = "Key Figures, seasonally adjusted"
        results = []
        for event in events:
            name = event.indicator.name
            if name == "Balance on Goods":
                pair = _key_pair(page, caption, "Balance on goods", period, previous, unit="$m")
                evidence = "Key Figures, seasonally adjusted; Balance on goods; $m"
            else:
                label = (
                    "Credits (Exports of goods)"
                    if name == "Exports of Goods (MoM)"
                    else "Debits (Imports of goods)"
                )
                table = _table(page, caption, required_row=label)
                current_column = _range_header(table, previous, period, percentage=True)
                row, label_index = _row(table, label)
                actual = _at(row, label_index + current_column, f"{label} current monthly %")
                levels = []
                for observation_period in (period, previous, two_back):
                    column = _period_header(table, observation_period, unit="$m")
                    value = _at(row, label_index + column, f"{label} · {observation_period} · $m")
                    levels.append(abs(value) if name == "Imports of Goods (MoM)" else value)
                current_value, previous_value, earlier = levels
                calculated = _rounded(_growth(current_value, previous_value, context=label), 1)
                if actual != calculated:
                    raise CollectionFetchError(
                        f"ABS key change and goods-level difference disagree for {label}"
                    )
                prior = _rounded(_growth(previous_value, earlier, context=label), 1)
                pair = actual, prior
                evidence = (
                    "Key Figures, seasonally adjusted; monthly % cross-checked to $m levels; "
                    "imports use absolute debit values"
                )
            results.append(_result(event, pair, evidence))
        return results, []


_ADAPTER_CLASSES = {
    LABOUR_FORCE: LabourForceAdapter,
    CPI: CPIAdapter,
    WPI: WagePriceIndexAdapter,
    BUILDING_ACTIVITY: BuildingActivityAdapter,
    CAPEX: CapexAdapter,
    BUSINESS_INDICATORS: BusinessIndicatorsAdapter,
    LENDING: LendingAdapter,
    BALANCE_OF_PAYMENTS: BalanceOfPaymentsAdapter,
    NATIONAL_ACCOUNTS: NationalAccountsAdapter,
    HOUSEHOLD_SPENDING: HouseholdSpendingAdapter,
    TRADE: TradeAdapter,
}


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    """Register every supported ABS release; exclusions deliberately stay manual."""

    for source_release, adapter_class in _ADAPTER_CLASSES.items():
        registry.register(
            source="abs",
            source_release=source_release,
            indicators=SUPPORTED_INDICATORS[source_release],
            adapter=adapter_class(client=client),
        )
