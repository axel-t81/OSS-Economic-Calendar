"""Deterministic ABS adapter tests; all publisher I/O is in memory."""

from __future__ import annotations

import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import openpyxl
from django.test import TestCase

from .adapters import abs as abs_adapters
from .adapters.abs import (
    ABS_RELEASE_SPECS,
    BUILDING_APPROVALS,
    CPI,
    EXCLUDED_INDICATORS,
    SUPPORTED_INDICATORS,
    register_adapters,
)
from .collector import AdapterRegistry, CollectionFetchError, Collector
from .http import HttpError, HttpResponse
from .models import Event, FetchAttempt, Indicator, ResultRevision
from .seed_data import ABS, INDICATORS

FIXTURES = Path(__file__).parent / "fixtures" / "abs"
ROOT = "https://www.abs.gov.au"
CPI_MONTHLY_URL = ROOT + (
    "/statistics/economy/price-indexes-and-inflation/"
    "consumer-price-index-australia/sep-2026/640106.xlsx"
)
CPI_QUARTERLY_URL = ROOT + (
    "/statistics/economy/price-indexes-and-inflation/"
    "consumer-price-index-australia/sep-2026/64010Appendix1a.xlsx"
)
NOW = datetime(2026, 12, 17, 0, 32, tzinfo=UTC)


class FakeHttpClient:
    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.requested = []

    def get(self, url: str, **kwargs) -> HttpResponse:
        self.requested.append(url)
        if url not in self.responses:
            raise HttpError(f"missing fixture for {url}")
        return HttpResponse(
            url=url,
            status=200,
            headers={},
            body=self.responses[url],
            retrieved_at=NOW,
        )


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def page(path: str, name: str) -> tuple[str, bytes]:
    return ROOT + path, fixture(name)


def fixture_http() -> FakeHttpClient:
    responses = dict(
        [
            page(
                "/statistics/labour/employment-and-unemployment/labour-force-australia/oct-2026",
                "labour_force_october.html",
            ),
            page(
                "/statistics/labour/employment-and-unemployment/labour-force-australia/sep-2026",
                "labour_force_september.html",
            ),
            page(
                "/statistics/economy/price-indexes-and-inflation/consumer-price-index-australia/sep-2026",
                "cpi_september.html",
            ),
            page(
                "/statistics/economy/price-indexes-and-inflation/consumer-price-index-australia/sep-2026/640106.xlsx",
                "cpi_monthly.xlsx",
            ),
            page(
                "/statistics/economy/price-indexes-and-inflation/consumer-price-index-australia/sep-2026/64010Appendix1a.xlsx",
                "cpi_quarterly.xlsx",
            ),
            page(
                "/statistics/economy/price-indexes-and-inflation/wage-price-index-australia/sep-2026",
                "wpi_september.html",
            ),
            page(
                "/statistics/economy/price-indexes-and-inflation/wage-price-index-australia/sep-2026/634501.xlsx",
                "wpi.xlsx",
            ),
            page(
                "/statistics/industry/building-and-construction/building-activity-australia/jun-2026",
                "building_activity_june.html",
            ),
            page(
                "/statistics/economy/business-indicators/private-new-capital-expenditure-and-expected-expenditure-australia/sep-2026",
                "capex_september.html",
            ),
            page(
                "/statistics/economy/business-indicators/business-indicators-australia/sep-2026",
                "business_indicators_september.html",
            ),
            page(
                "/statistics/economy/finance/lending-indicators/sep-quarter-2026",
                "lending_september.html",
            ),
            page(
                "/statistics/economy/international-trade/balance-payments-and-international-investment-position-australia/sep-2026",
                "balance_payments_september.html",
            ),
            page(
                "/statistics/economy/national-accounts/australian-national-accounts-national-income-expenditure-and-product/sep-2026",
                "national_accounts_september.html",
            ),
            page(
                "/statistics/economy/finance/monthly-household-spending-indicator/oct-2026",
                "household_spending_october.html",
            ),
            page(
                "/statistics/economy/international-trade/international-trade-goods/oct-2026",
                "trade_october.html",
            ),
        ]
    )
    return FakeHttpClient(responses)


def make_event(source_release: str, name: str, reference_period: date) -> Event:
    frequency = (
        Indicator.Frequency.QUARTERLY
        if name
        in {
            "Consumer Price Index (QoQ)",
            "Consumer Price Index (YoY, Quarterly)",
            "Trimmed Mean CPI (YoY, Quarterly)",
        }
        or source_release
        in {
            abs_adapters.WPI,
            abs_adapters.BUILDING_ACTIVITY,
            abs_adapters.CAPEX,
            abs_adapters.BUSINESS_INDICATORS,
            abs_adapters.LENDING,
            abs_adapters.BALANCE_OF_PAYMENTS,
            abs_adapters.NATIONAL_ACCOUNTS,
        }
        else Indicator.Frequency.MONTHLY
    )
    indicator = Indicator(
        name=name,
        frequency=frequency,
        measure=Indicator.Measure.LEVEL,
        unit="%",
        source=Indicator.Source.ABS,
        source_release=source_release,
    )
    return Event(
        indicator=indicator,
        reference_period=reference_period,
        release_at=NOW - timedelta(hours=1),
    )


def family_events(source_release: str) -> list[Event]:
    if source_release in {
        abs_adapters.LABOUR_FORCE,
        abs_adapters.HOUSEHOLD_SPENDING,
        abs_adapters.TRADE,
    }:
        period = date(2026, 10, 1)
    elif source_release == abs_adapters.BUILDING_ACTIVITY:
        period = date(2026, 4, 1)
    elif source_release == CPI:
        return [
            make_event(
                source_release,
                name,
                date(2026, 7, 1)
                if "Quarterly" in name or name.endswith("(QoQ)")
                else date(2026, 9, 1),
            )
            for name in SUPPORTED_INDICATORS[source_release]
        ]
    else:
        period = date(2026, 7, 1)
    return [
        make_event(source_release, name, period) for name in SUPPORTED_INDICATORS[source_release]
    ]


def values(source) -> dict[str, tuple[Decimal, Decimal]]:
    return {result.indicator: (result.actual, result.previous) for result in source.results}


class ABSSupportTests(TestCase):
    def test_support_covers_the_catalogue_and_exclusions_are_not_registered(self) -> None:
        catalogue = {row["name"] for row in INDICATORS if row["source"] == ABS}
        supported = set().union(*SUPPORTED_INDICATORS.values())
        excluded = set().union(*(set(rows) for rows in EXCLUDED_INDICATORS.values()))
        self.assertEqual(supported | excluded, catalogue)
        self.assertEqual(len(supported), 34)
        self.assertFalse(supported & excluded)
        self.assertEqual(
            set(EXCLUDED_INDICATORS[BUILDING_APPROVALS]),
            {
                "Dwelling Approvals (MoM, Preliminary)",
                "Dwelling Approvals (YoY, Preliminary)",
                "Private Sector House Approvals (MoM, Preliminary)",
            },
        )
        self.assertNotIn("Table 17", ABS_RELEASE_SPECS[CPI].method)
        self.assertNotIn("Table 001", ABS_RELEASE_SPECS[abs_adapters.LABOUR_FORCE].method)

        registry = AdapterRegistry()
        register_adapters(registry, client=fixture_http())
        for source_release, names in SUPPORTED_INDICATORS.items():
            event = family_events(source_release)[0]
            registration = registry.for_event(event)
            self.assertIsNotNone(registration)
            self.assertEqual(registration.indicator_names, names)
        for name in EXCLUDED_INDICATORS[BUILDING_APPROVALS]:
            event = make_event(BUILDING_APPROVALS, name, date(2026, 10, 1))
            self.assertIsNone(registry.for_event(event))


class ABSDirectParsingTests(TestCase):
    def test_every_supported_release_family(self) -> None:
        expected = {
            abs_adapters.LABOUR_FORCE: {
                "Employment Change": ("-43.5", "-39.3"),
                "Full-Time Employment Change": ("-2.9", "34.4"),
                "Part-Time Employment Change": ("-40.6", "-73.7"),
                "Unemployment Rate": ("4.9", "4.7"),
                "Participation Rate": ("66.6", "66.8"),
            },
            CPI: {
                "Consumer Price Index (MoM)": ("0.8", "0.4"),
                "Consumer Price Index (YoY)": ("4.3", "4.0"),
                "Consumer Price Index (Index)": ("104.34", "103.50"),
                "Trimmed Mean CPI (MoM)": ("0.3", "0.2"),
                "Trimmed Mean CPI (YoY)": ("3.6", "3.5"),
                "Consumer Price Index (QoQ)": ("1.1", "0.7"),
                "Consumer Price Index (YoY, Quarterly)": ("4.0", "4.0"),
                "Trimmed Mean CPI (YoY, Quarterly)": ("3.7", "3.6"),
            },
            abs_adapters.WPI: {
                "Wage Price Index (QoQ)": ("1.1", "0.7"),
                "Wage Price Index (YoY)": ("3.5", "3.2"),
            },
            abs_adapters.BUILDING_ACTIVITY: {"Construction Work Done (QoQ)": ("1.1", "1.8")},
            abs_adapters.CAPEX: {
                "Building Capital Expenditure (QoQ)": ("1.7", "3.0"),
                "Plant, Machinery & Equipment Capital Expenditure (QoQ)": ("23.1", "-6.8"),
                "Private Capital Expenditure (QoQ)": ("12.2", "-2.0"),
            },
            abs_adapters.BUSINESS_INDICATORS: {
                "Company Gross Profits (QoQ)": ("1.5", "3.2"),
                "Business Inventories (QoQ)": ("0.4", "-0.1"),
            },
            abs_adapters.LENDING: {"New Owner-Occupier Loan Commitments (QoQ)": ("-5.3", "-4.0")},
            abs_adapters.BALANCE_OF_PAYMENTS: {"Current Account Balance": ("-37728", "-32828")},
            abs_adapters.NATIONAL_ACCOUNTS: {
                "Net Exports Contribution to GDP Growth (QoQ)": ("-0.9", "0.0"),
                "Gross Domestic Product (QoQ)": ("0.3", "0.5"),
                "Gross Domestic Product (YoY)": ("1.9", "2.0"),
                "GDP Capital Expenditure (QoQ)": ("3.1", "0.4"),
                "GDP Chain Price Index (QoQ)": ("1.7", "-0.6"),
                "GDP Final Consumption (QoQ)": ("0.6", "0.5"),
            },
            abs_adapters.HOUSEHOLD_SPENDING: {
                "Household Spending (MoM)": ("0.1", "0.5"),
                "Household Spending (YoY)": ("5.4", "6.8"),
            },
            abs_adapters.TRADE: {
                "Balance on Goods": ("1538", "2775"),
                "Exports of Goods (MoM)": ("-0.9", "2.3"),
                "Imports of Goods (MoM)": ("1.8", "-3.3"),
            },
        }
        for source_release, expected_values in expected.items():
            with self.subTest(source_release=source_release):
                client = fixture_http()
                registry = AdapterRegistry()
                register_adapters(registry, client=client)
                events = family_events(source_release)
                source = registry.for_event(events[0]).adapter.collect(events)
                actual = values(source)
                self.assertEqual(set(actual), set(expected_values))
                for name, pair in expected_values.items():
                    self.assertEqual(actual[name], tuple(Decimal(value) for value in pair))
                self.assertTrue(all(result.evidence for result in source.results))
                self.assertTrue(source.source_url.startswith(ROOT))
        self.assertEqual(len(actual), 3)

    def test_workbook_discovery_ignores_unrelated_external_links(self) -> None:
        client = fixture_http()
        adapter = abs_adapters.WagePriceIndexAdapter(client=client)
        adapter.collect(family_events(abs_adapters.WPI))
        self.assertTrue(any(url.endswith("634501.xlsx") for url in client.requested))

    def test_workbook_rejects_changed_unit_basis_id_and_period(self) -> None:
        url = CPI_MONTHLY_URL
        variants = {}
        for label, cell, value in (
            ("unit", "B2", "Index Points"),
            ("basis", "B3", "Seasonally Adjusted"),
            ("series id", "B10", "CHANGED"),
            ("period", "A12", datetime(2026, 7, 1)),
        ):
            workbook = openpyxl.load_workbook(io.BytesIO(fixture("cpi_monthly.xlsx")))
            workbook["Data1"][cell] = value
            output = io.BytesIO()
            workbook.save(output)
            variants[label] = output.getvalue()
        for label, body in variants.items():
            with self.subTest(change=label):
                client = fixture_http()
                client.responses[url] = body
                adapter = abs_adapters.CPIAdapter(client=client)
                with self.assertRaises(CollectionFetchError):
                    adapter.collect(
                        [make_event(CPI, "Consumer Price Index (MoM)", date(2026, 9, 1))]
                    )

    def test_quarterly_cpi_has_no_original_basis_fallback(self) -> None:
        url = CPI_QUARTERLY_URL
        workbook = openpyxl.load_workbook(io.BytesIO(fixture("cpi_quarterly.xlsx")))
        workbook["Data1"]["B3"] = "Original"
        output = io.BytesIO()
        workbook.save(output)
        client = fixture_http()
        client.responses[url] = output.getvalue()
        adapter = abs_adapters.CPIAdapter(client=client)
        event = make_event(CPI, "Consumer Price Index (QoQ)", date(2026, 7, 1))
        with self.assertRaisesMessage(CollectionFetchError, "label/unit/basis/frequency/ID"):
            adapter.collect([event])

    def test_missing_download_and_invalid_xlsx_fail_closed(self) -> None:
        monthly_url = CPI_MONTHLY_URL
        for body in (None, b"not an xlsx"):
            with self.subTest(body=body):
                client = fixture_http()
                if body is None:
                    del client.responses[monthly_url]
                else:
                    client.responses[monthly_url] = body
                adapter = abs_adapters.CPIAdapter(client=client)
                with self.assertRaises(CollectionFetchError):
                    adapter.collect(
                        [make_event(CPI, "Consumer Price Index (MoM)", date(2026, 9, 1))]
                    )

    def test_changed_markup_and_reference_period_mismatch_fail(self) -> None:
        client = fixture_http()
        business_url = (
            ROOT + "/statistics/economy/business-indicators/business-indicators-australia/sep-2026"
        )
        client.responses[business_url] = client.responses[business_url].replace(
            b"CGOP, seasonally adjusted", b"CGOP, original"
        )
        adapter = abs_adapters.BusinessIndicatorsAdapter(client=client)
        with self.assertRaisesMessage(CollectionFetchError, "captioned"):
            adapter.collect(family_events(abs_adapters.BUSINESS_INDICATORS))

        mixed = [
            make_event(CPI, "Consumer Price Index (MoM)", date(2026, 8, 1)),
            make_event(CPI, "Consumer Price Index (QoQ)", date(2026, 7, 1)),
        ]
        with self.assertRaisesMessage(CollectionFetchError, "one ABS publication period"):
            abs_adapters.CPIAdapter(client=fixture_http()).collect(mixed)

    def test_current_change_uses_the_validated_column(self) -> None:
        client = fixture_http()
        url = (
            ROOT
            + "/statistics/industry/building-and-construction/building-activity-australia/jun-2026"
        )
        client.responses[url] = (
            client.responses[url]
            .replace(
                b"<th></th><th>Jun qtr 26 $m</th><th>Mar qtr 26 to Jun qtr 26 % change</th>",
                (
                    b"<th></th><th>Note</th><th>Jun qtr 26 $m</th>"
                    b"<th>Mar qtr 26 to Jun qtr 26 % change</th>"
                ),
            )
            .replace(
                b"<th></th><th>Total value of work done</th><td>45,834.8</td><td>1.1</td>",
                (
                    b"<th></th><th>Total value of work done</th><td>checked</td>"
                    b"<td>45,834.8</td><td>1.1</td>"
                ),
            )
        )
        source = abs_adapters.BuildingActivityAdapter(client=client).collect(
            family_events(abs_adapters.BUILDING_ACTIVITY)
        )
        self.assertEqual(source.results[0].actual, Decimal("1.1"))

    def test_direct_labour_change_must_agree_with_key_statistics(self) -> None:
        client = fixture_http()
        url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/oct-2026"
        )
        client.responses[url] = client.responses[url].replace(
            b"employment decreased by 43,500 people", b"employment decreased by 43,400 people"
        )
        adapter = abs_adapters.LabourForceAdapter(client=client)
        with self.assertRaisesMessage(CollectionFetchError, "sentence disagree"):
            adapter.collect(family_events(abs_adapters.LABOUR_FORCE))

    def test_labour_split_sum_mismatch_fails_closed(self) -> None:
        client = fixture_http()
        url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/oct-2026"
        )
        client.responses[url] = client.responses[url].replace(
            b"Full-time employment decreased by 2,900", b"Full-time employment decreased by 1,900"
        )
        adapter = abs_adapters.LabourForceAdapter(client=client)
        with self.assertRaisesMessage(CollectionFetchError, "do not sum"):
            adapter.collect(family_events(abs_adapters.LABOUR_FORCE))

    def test_labour_split_sum_allows_abs_100_person_rounding(self) -> None:
        client = fixture_http()
        url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/oct-2026"
        )
        client.responses[url] = client.responses[url].replace(
            b"Full-time employment decreased by 2,900", b"Full-time employment decreased by 2,800"
        )
        source = abs_adapters.LabourForceAdapter(client=client).collect(
            family_events(abs_adapters.LABOUR_FORCE)
        )
        by_name = {result.indicator: result for result in source.results}
        self.assertEqual(by_name["Full-Time Employment Change"].actual, Decimal("-2.8"))
        self.assertEqual(by_name["Part-Time Employment Change"].actual, Decimal("-40.6"))

    def test_labour_rates_and_actuals_survive_unavailable_prior_release(self) -> None:
        client = fixture_http()
        previous_url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/sep-2026"
        )
        del client.responses[previous_url]
        source = abs_adapters.LabourForceAdapter(client=client).collect(
            family_events(abs_adapters.LABOUR_FORCE)
        )
        by_name = {result.indicator: result for result in source.results}
        self.assertEqual(by_name["Employment Change"].actual, Decimal("-43.5"))
        self.assertIsNone(by_name["Employment Change"].previous)
        self.assertEqual(by_name["Unemployment Rate"].actual, Decimal("4.9"))
        self.assertEqual(by_name["Unemployment Rate"].previous, Decimal("4.7"))
        self.assertEqual(by_name["Participation Rate"].previous, Decimal("66.8"))
        self.assertIn("previous left blank", by_name["Employment Change"].evidence)

    def test_labour_rates_only_do_not_fetch_prior_release(self) -> None:
        client = fixture_http()
        previous_url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/sep-2026"
        )
        events = [
            event
            for event in family_events(abs_adapters.LABOUR_FORCE)
            if event.indicator.name in {"Unemployment Rate", "Participation Rate"}
        ]
        abs_adapters.LabourForceAdapter(client=client).collect(events)
        self.assertNotIn(previous_url, client.requested)

    def test_labour_old_prior_narrative_keeps_total_previous_but_not_splits(self) -> None:
        client = fixture_http()
        previous_url = (
            ROOT + "/statistics/labour/employment-and-unemployment/labour-force-australia/sep-2026"
        )
        old_paragraph = (
            b"<p>In trend terms, in September 2026, employment decreased by 39,300 people "
            b"(-0.3%) to 14,782,700 people.</p>"
        )
        changed = fixture("labour_force_september.html").replace(
            (
                b"<p>In September 2026, employment decreased by 39,300 people (-0.3%) to "
                b"14,782,700 people in seasonally adjusted terms. Full-time employment increased "
                b"by 34,400 to 10,232,400 people, and part-time employment decreased by 73,700 "
                b"to 4,550,200 people.</p>"
            ),
            old_paragraph,
        )
        client.responses[previous_url] = changed
        source = abs_adapters.LabourForceAdapter(client=client).collect(
            family_events(abs_adapters.LABOUR_FORCE)
        )
        by_name = {result.indicator: result for result in source.results}
        self.assertEqual(by_name["Employment Change"].previous, Decimal("-39.3"))
        self.assertIsNone(by_name["Full-Time Employment Change"].previous)
        self.assertIsNone(by_name["Part-Time Employment Change"].previous)
        self.assertEqual(by_name["Full-Time Employment Change"].actual, Decimal("-2.9"))

    def test_abs_footnote_markers_may_change_without_breaking_mappings(self) -> None:
        client = fixture_http()
        capex_url = (
            ROOT + "/statistics/economy/business-indicators/"
            "private-new-capital-expenditure-and-expected-expenditure-australia/sep-2026"
        )
        client.responses[capex_url] = (
            client.responses[capex_url]
            .replace(b"Seasonally adjusted(a)", b"Seasonally adjusted(b)")
            .replace(b"Trend(a)", b"Trend(b)")
        )
        capex = abs_adapters.CapexAdapter(client=client).collect(family_events(abs_adapters.CAPEX))
        self.assertEqual(
            {result.indicator: result.actual for result in capex.results},
            {
                "Building Capital Expenditure (QoQ)": Decimal("1.7"),
                "Plant, Machinery & Equipment Capital Expenditure (QoQ)": Decimal("23.1"),
                "Private Capital Expenditure (QoQ)": Decimal("12.2"),
            },
        )

        bop_url = (
            ROOT + "/statistics/economy/international-trade/"
            "balance-payments-and-international-investment-position-australia/sep-2026"
        )
        client.responses[bop_url] = client.responses[bop_url].replace(
            b"Balance on current account (a)", b"Balance on current account (b)"
        )
        bop = abs_adapters.BalanceOfPaymentsAdapter(client=client).collect(
            family_events(abs_adapters.BALANCE_OF_PAYMENTS)
        )
        self.assertEqual(bop.results[0].actual, Decimal("-37728"))

        building_url = (
            ROOT
            + "/statistics/industry/building-and-construction/building-activity-australia/jun-2026"
        )
        client.responses[building_url] = client.responses[building_url].replace(
            b"chain volume measures (a)", b"chain volume measures"
        )
        building = abs_adapters.BuildingActivityAdapter(client=client).collect(
            family_events(abs_adapters.BUILDING_ACTIVITY)
        )
        self.assertEqual(building.results[0].actual, Decimal("1.1"))

    def test_national_accounts_accepts_known_yoy_heading_synonym(self) -> None:
        client = fixture_http()
        url = (
            ROOT + "/statistics/economy/national-accounts/"
            "australian-national-accounts-national-income-expenditure-and-product/sep-2026"
        )
        client.responses[url] = client.responses[url].replace(
            b"Through the year (%)", b"Through the year growth (%)"
        )
        source = abs_adapters.NationalAccountsAdapter(client=client).collect(
            family_events(abs_adapters.NATIONAL_ACCOUNTS)
        )
        by_name = {result.indicator: result for result in source.results}
        self.assertEqual(by_name["Gross Domestic Product (YoY)"].actual, Decimal("1.9"))
        self.assertEqual(by_name["Gross Domestic Product (YoY)"].previous, Decimal("2.0"))

    def test_trade_rejects_non_million_level_headers(self) -> None:
        client = fixture_http()
        url = ROOT + "/statistics/economy/international-trade/international-trade-goods/oct-2026"
        client.responses[url] = client.responses[url].replace(b"($m)", b"($b)")
        with self.assertRaisesMessage(CollectionFetchError, "unit ($m)"):
            abs_adapters.TradeAdapter(client=client).collect(family_events(abs_adapters.TRADE))


class ABSCollectorIntegrationTests(TestCase):
    def setUp(self) -> None:
        self.client = fixture_http()
        self.registry = AdapterRegistry()
        register_adapters(self.registry, client=self.client)
        self.release_at = datetime(2026, 10, 28, 0, 30, tzinfo=UTC)
        self.events = []
        for event in family_events(CPI):
            event.indicator.save()
            event.release_at = self.release_at
            event.consensus = Decimal("9.900")
            event.save()
            self.events.append(event)

    def test_due_atomic_collection_idempotence_and_revision(self) -> None:
        collector = Collector(registry=self.registry)
        before = self.release_at + timedelta(minutes=1, seconds=59)
        self.assertEqual(collector.eligible_events(now=before), [])
        due = self.release_at + timedelta(minutes=2)
        self.assertEqual(len(collector.eligible_events(now=due)), 8)
        report = collector.run(now=due)
        self.assertEqual(report.failed_count, 0)
        self.assertEqual(report.updated_count, 8)
        self.assertEqual(ResultRevision.objects.count(), 16)
        self.assertEqual(FetchAttempt.objects.count(), 8)
        for event in self.events:
            event.refresh_from_db()
            self.assertIsNotNone(event.actual)
            self.assertIsNotNone(event.previous)
            self.assertEqual(event.consensus, Decimal("9.900"))
            self.assertEqual(event.collection_state.status, "collected")
        self.assertEqual(Event.objects.filter(source_url__contains="/sep-2026").count(), 8)
        self.assertTrue(
            any("64010Appendix1a.xlsx" in attempt.notes for attempt in FetchAttempt.objects.all())
        )

        self.assertEqual(collector.run(now=due).event_count, 0)
        reconciled = collector.run(now=due, reconcile=True)
        self.assertEqual(reconciled.updated_count, 0)
        self.assertEqual(reconciled.unchanged_count, 8)
        self.assertEqual(ResultRevision.objects.count(), 16)
        self.assertEqual(FetchAttempt.objects.count(), 16)

        workbook_url = CPI_QUARTERLY_URL
        workbook = openpyxl.load_workbook(io.BytesIO(fixture("cpi_quarterly.xlsx")))
        workbook["Data1"]["B12"] = 1.2
        output = io.BytesIO()
        workbook.save(output)
        self.client.responses[workbook_url] = output.getvalue()
        revised = collector.run(now=due, reconcile=True)
        self.assertEqual(revised.updated_count, 1)
        revision = ResultRevision.objects.filter(
            event__indicator__name="Consumer Price Index (QoQ)", field="actual"
        ).first()
        self.assertEqual(revision.old_value, Decimal("1.1"))
        self.assertEqual(revision.new_value, Decimal("1.2"))

    def test_bad_row_rolls_back_the_whole_mixed_cpi_release(self) -> None:
        workbook_url = CPI_QUARTERLY_URL
        workbook = openpyxl.load_workbook(io.BytesIO(fixture("cpi_quarterly.xlsx")))
        workbook["Data1"]["C3"] = "Original"
        output = io.BytesIO()
        workbook.save(output)
        self.client.responses[workbook_url] = output.getvalue()
        report = Collector(registry=self.registry).run(now=self.release_at + timedelta(minutes=2))
        self.assertEqual(report.failed_count, 1)
        self.assertTrue(Event.objects.filter(actual__isnull=True).count() == 8)
        self.assertEqual(ResultRevision.objects.count(), 0)
        self.assertEqual(FetchAttempt.objects.filter(outcome="succeeded").count(), 0)

    def test_missing_value_does_not_clear_existing_results(self) -> None:
        due = self.release_at + timedelta(minutes=2)
        collector = Collector(registry=self.registry)
        collector.run(now=due)
        before = list(Event.objects.order_by("id").values_list("actual", "previous"))
        workbook_url = CPI_QUARTERLY_URL
        workbook = openpyxl.load_workbook(io.BytesIO(fixture("cpi_quarterly.xlsx")))
        workbook["Data1"]["B12"] = None
        output = io.BytesIO()
        workbook.save(output)
        self.client.responses[workbook_url] = output.getvalue()
        report = collector.run(now=due, reconcile=True)
        self.assertEqual(report.failed_count, 1)
        self.assertEqual(
            list(Event.objects.order_by("id").values_list("actual", "previous")), before
        )
