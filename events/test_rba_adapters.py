"""Publisher-derived RBA adapter tests; all HTTP is deterministic and in memory."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from django.test import TestCase

from .adapters.rba import (
    CASH_RATE_DECISION,
    CASH_RATE_TARGET,
    COMMODITY_PRICES,
    COMMODITY_SDR_YOY,
    EXCLUDED_SERIES,
    FINANCIAL_AGGREGATES,
    HOUSING_CREDIT,
    PRIVATE_CREDIT_MOM,
    PRIVATE_CREDIT_YOY,
    SUPPORTED_INDICATORS,
    CashRateAdapter,
    CommodityPricesAdapter,
    FinancialAggregatesAdapter,
    register_adapters,
)
from .collector import AdapterRegistry, CollectionFetchError, Collector
from .http import HttpError, HttpResponse
from .models import Event, FetchAttempt, Indicator, ResultRevision

FIXTURES = Path(__file__).parent / "fixtures" / "rba"
SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
RETRIEVED_AT = datetime(2026, 12, 16, 1, 1, tzinfo=UTC)

FIN_INDEX = "https://www.rba.gov.au/statistics/frequency/fin-agg/2026/"
FIN_CURRENT = "https://www.rba.gov.au/statistics/frequency/fin-agg/2026/fin-agg-1026.html"
FIN_PREVIOUS = "https://www.rba.gov.au/statistics/frequency/fin-agg/2026/fin-agg-0926.html"
COMMODITY_INDEX = "https://www.rba.gov.au/statistics/frequency/commodity-prices/2026/"
COMMODITY_CURRENT = (
    "https://www.rba.gov.au/statistics/frequency/commodity-prices/2026/icp-1126.html"
)
COMMODITY_PREVIOUS = (
    "https://www.rba.gov.au/statistics/frequency/commodity-prices/2026/icp-1026.html"
)
MEDIA_2026 = "https://www.rba.gov.au/media-releases/2026/"
MEDIA_2025 = "https://www.rba.gov.au/media-releases/2025/"
MEDIA_2024 = "https://www.rba.gov.au/media-releases/2024/"
CASH_UNCHANGED = "https://www.rba.gov.au/media-releases/2026/mr-26-33.html"
CASH_RAISED = "https://www.rba.gov.au/media-releases/2026/mr-26-30.html"
CASH_RAISED_PREVIOUS = "https://www.rba.gov.au/media-releases/2026/mr-26-27.html"
CASH_YEAR_START = "https://www.rba.gov.au/media-releases/2026/mr-26-03.html"
CASH_PRIOR_YEAR = "https://www.rba.gov.au/media-releases/2025/mr-25-33.html"
CASH_LOWERED = "https://www.rba.gov.au/media-releases/2025/mr-25-22.html"
CASH_LOWERED_PREVIOUS = "https://www.rba.gov.au/media-releases/2025/mr-25-17.html"
CASH_2025_UNCHANGED_ES = "https://www.rba.gov.au/media-releases/2025/mr-25-10.html"
CASH_2025_LOWER_NO_BP = "https://www.rba.gov.au/media-releases/2025/mr-25-03.html"
CASH_2024_UNCHANGED_ES = "https://www.rba.gov.au/media-releases/2024/mr-24-27.html"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeHttpClient:
    """The production PublisherClient sees the same response API without any network."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = dict(pages)
        self.calls: list[str] = []

    @classmethod
    def from_fixtures(cls, pages: dict[str, str]) -> FakeHttpClient:
        return cls({url: fixture(name) for url, name in pages.items()})

    def get(self, url: str, **kwargs) -> HttpResponse:
        self.calls.append(url)
        if url not in self.pages:
            raise HttpError(f"HTTP 404 from {url}")
        return HttpResponse(url, 200, {}, self.pages[url], RETRIEVED_AT)

    def set(self, url: str, body: bytes | str) -> None:
        self.pages[url] = body.encode() if isinstance(body, str) else body


def financial_pages() -> FakeHttpClient:
    return FakeHttpClient.from_fixtures(
        {
            FIN_INDEX: "fin-agg-index-2026.html",
            FIN_CURRENT: "fin-agg-1026.html",
            FIN_PREVIOUS: "fin-agg-0926.html",
        }
    )


def commodity_pages() -> FakeHttpClient:
    return FakeHttpClient.from_fixtures(
        {
            COMMODITY_INDEX: "commodity-index-2026.html",
            COMMODITY_CURRENT: "commodity-1126.html",
            COMMODITY_PREVIOUS: "commodity-1026.html",
        }
    )


def cash_pages() -> FakeHttpClient:
    return FakeHttpClient.from_fixtures(
        {
            MEDIA_2026: "media-index-2026.html",
            MEDIA_2025: "media-index-2025.html",
            MEDIA_2024: "media-index-2024.html",
            CASH_UNCHANGED: "mr-26-33.html",
            CASH_RAISED: "mr-26-30.html",
            CASH_RAISED_PREVIOUS: "mr-26-27.html",
            CASH_YEAR_START: "mr-26-03.html",
            CASH_PRIOR_YEAR: "mr-25-33.html",
            CASH_LOWERED: "mr-25-22.html",
            CASH_LOWERED_PREVIOUS: "mr-25-17.html",
            CASH_2025_UNCHANGED_ES: "mr-25-10.html",
            CASH_2025_LOWER_NO_BP: "mr-25-03.html",
            CASH_2024_UNCHANGED_ES: "mr-24-27.html",
        }
    )


class RBAAdapterTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.housing = cls.indicator(HOUSING_CREDIT, "mom", FINANCIAL_AGGREGATES)
        cls.credit_mom = cls.indicator(PRIVATE_CREDIT_MOM, "mom", FINANCIAL_AGGREGATES)
        cls.credit_yoy = cls.indicator(PRIVATE_CREDIT_YOY, "yoy", FINANCIAL_AGGREGATES)
        cls.commodity = cls.indicator(COMMODITY_SDR_YOY, "yoy", COMMODITY_PRICES)
        cls.cash = cls.indicator(
            CASH_RATE_TARGET, "level", CASH_RATE_DECISION, Indicator.Frequency.IRREGULAR
        )

    @staticmethod
    def indicator(
        name: str,
        measure: str,
        source_release: str,
        frequency: str = Indicator.Frequency.MONTHLY,
    ) -> Indicator:
        return Indicator.objects.create(
            name=name,
            frequency=frequency,
            measure=measure,
            unit="%",
            source=Indicator.Source.RBA,
            source_release=source_release,
        )

    def event(
        self,
        indicator: Indicator,
        period: date,
        release_at: datetime,
        **values,
    ) -> Event:
        return Event.objects.create(
            indicator=indicator,
            reference_period=period,
            release_at=release_at,
            **values,
        )

    def financial_events(self, **values) -> list[Event]:
        released = datetime(2026, 11, 30, 11, 30, tzinfo=SYDNEY)
        return [
            self.event(indicator, date(2026, 10, 1), released, **values)
            for indicator in (self.housing, self.credit_mom, self.credit_yoy)
        ]

    def commodity_event(self, **values) -> Event:
        return self.event(
            self.commodity,
            date(2026, 11, 1),
            datetime(2026, 12, 1, 16, 30, tzinfo=SYDNEY),
            **values,
        )

    def cash_event(self, year: int, month: int, day: int, **values) -> Event:
        return self.event(
            self.cash,
            date(year, month, 1),
            datetime(year, month, day, 14, 30, tzinfo=SYDNEY),
            **values,
        )

    def test_financial_aggregates_exact_rows_and_column_groups(self) -> None:
        http = financial_pages()
        source = FinancialAggregatesAdapter(client=http).collect(self.financial_events())

        self.assertEqual(source.source_url, FIN_CURRENT)
        self.assertEqual(source.retrieved_at, RETRIEVED_AT)
        by_name = {result.indicator.name: result for result in source.results}
        self.assertEqual(
            (by_name[HOUSING_CREDIT].actual, by_name[HOUSING_CREDIT].previous),
            (Decimal("0.4"), Decimal("0.4")),
        )
        self.assertEqual(
            (by_name[PRIVATE_CREDIT_MOM].actual, by_name[PRIVATE_CREDIT_MOM].previous),
            (Decimal("0.4"), Decimal("0.6")),
        )
        self.assertEqual(
            (by_name[PRIVATE_CREDIT_YOY].actual, by_name[PRIVATE_CREDIT_YOY].previous),
            (Decimal("8.1"), Decimal("8.4")),
        )
        self.assertIn(FIN_PREVIOUS, by_name[PRIVATE_CREDIT_YOY].evidence)
        self.assertNotEqual(by_name[HOUSING_CREDIT].actual, by_name[PRIVATE_CREDIT_MOM].previous)
        self.assertEqual(http.calls, [FIN_INDEX, FIN_CURRENT, FIN_PREVIOUS])

    def test_financial_aggregates_reject_misdated_columns(self) -> None:
        http = financial_pages()
        body = fixture("fin-agg-1026.html").replace(b"<th>Oct 26</th>", b"<th>Oct 25</th>", 1)
        http.set(FIN_CURRENT, body)
        with self.assertRaisesRegex(CollectionFetchError, "columns do not match"):
            FinancialAggregatesAdapter(client=http).collect(self.financial_events())

    def test_financial_aggregates_reject_duplicate_decoded_housing_row(self) -> None:
        http = financial_pages()
        duplicate = (
            b'<tr><th scope="row">&ndash; Housing</th><td>9</td><td>9</td>'
            b"<td></td><td>9</td><td>9</td></tr>"
        )
        http.set(
            FIN_CURRENT, fixture("fin-agg-1026.html").replace(b"</tbody>", duplicate + b"</tbody>")
        )
        with self.assertRaisesRegex(CollectionFetchError, "duplicate.*Housing"):
            FinancialAggregatesAdapter(client=http).collect(self.financial_events())

    def test_commodity_uses_annual_sdr_and_prior_release_not_aud_or_monthly(self) -> None:
        http = commodity_pages()
        source = CommodityPricesAdapter(client=http).collect([self.commodity_event()])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("8.1"), Decimal("12.5")))
        self.assertEqual(source.source_url, COMMODITY_CURRENT)
        self.assertIn(COMMODITY_PREVIOUS, result.evidence)
        self.assertNotEqual(result.actual, Decimal("2.9"))  # annual AUD distractor
        self.assertNotEqual(result.actual, Decimal("7.6"))  # spot-price bulk distractor
        self.assertEqual(http.calls, [COMMODITY_INDEX, COMMODITY_CURRENT, COMMODITY_PREVIOUS])

    def test_commodity_decreased_wording_is_negative(self) -> None:
        http = commodity_pages()
        http.set(
            COMMODITY_CURRENT,
            fixture("commodity-1126.html").replace(
                b"has increased by 8.1 per cent in SDR terms",
                b"has decreased by 8.1 per cent in SDR terms",
            ),
        )
        source = CommodityPricesAdapter(client=http).collect([self.commodity_event()])
        self.assertEqual(source.results[0].actual, Decimal("-8.1"))

    def test_commodity_rejects_signed_directional_magnitudes(self) -> None:
        event = self.commodity_event()
        for direction in ("increased", "decreased"):
            with self.subTest(direction=direction):
                http = commodity_pages()
                http.set(
                    COMMODITY_CURRENT,
                    fixture("commodity-1126.html").replace(
                        b"has increased by 8.1 per cent in SDR terms",
                        f"has {direction} by -8.1 per cent in SDR terms".encode(),
                    ),
                )
                with self.assertRaisesRegex(CollectionFetchError, "must not be negative"):
                    CommodityPricesAdapter(client=http).collect([event])

    def test_commodity_rejects_ambiguous_sdr_paragraphs(self) -> None:
        http = commodity_pages()
        extra = b"<p>Over the past year, the index has increased by 99.0 per cent in SDR terms.</p>"
        http.set(
            COMMODITY_CURRENT,
            fixture("commodity-1126.html").replace(b"</body>", extra + b"</body>"),
        )
        with self.assertRaisesRegex(CollectionFetchError, "expected one headline"):
            CommodityPricesAdapter(client=http).collect([self.commodity_event()])

    def test_unchanged_cash_rate_supplies_previous_without_a_prior_fetch(self) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 12, 8)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.85"), Decimal("4.85")))
        self.assertEqual(source.source_url, CASH_UNCHANGED)
        self.assertEqual(http.calls, [MEDIA_2026, CASH_UNCHANGED])

    def test_raised_cash_rate_uses_preceding_decision_not_voting_sentence(self) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 11, 3)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.85"), Decimal("4.60")))
        self.assertIn(CASH_RAISED_PREVIOUS, result.evidence)
        self.assertEqual(http.calls, [MEDIA_2026, CASH_RAISED, CASH_RAISED_PREVIOUS])

    def test_lowered_cash_rate_wording(self) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2025, 8, 12)])
        self.assertEqual(
            (source.results[0].actual, source.results[0].previous),
            (Decimal("3.60"), Decimal("3.85")),
        )
        self.assertEqual(source.source_url, CASH_LOWERED)

    def test_first_decision_of_year_uses_previous_year_index_and_optional_target_wording(
        self,
    ) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 2, 3)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("3.85"), Decimal("3.60")))
        self.assertIn(CASH_PRIOR_YEAR, result.evidence)
        self.assertEqual(http.calls, [MEDIA_2026, CASH_YEAR_START, MEDIA_2025, CASH_PRIOR_YEAR])

    def test_delayed_or_missing_current_statement_fails_without_guessing_url(self) -> None:
        http = cash_pages()
        with self.assertRaisesRegex(CollectionFetchError, "no unambiguous.*2026-12-15"):
            CashRateAdapter(client=http).collect([self.cash_event(2026, 12, 15)])
        self.assertEqual(http.calls, [MEDIA_2026])

    def test_cash_rate_rejects_inconsistent_previous_decision(self) -> None:
        http = cash_pages()
        http.set(
            CASH_RAISED,
            fixture("mr-26-30.html").replace(b"to 4.85 per cent", b"to 4.90 per cent", 1),
        )
        with self.assertRaisesRegex(CollectionFetchError, "does not reconcile"):
            CashRateAdapter(client=http).collect([self.cash_event(2026, 11, 3)])

    def test_unchanged_es_balances_clause_is_supported(self) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2025, 4, 1)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.10"), Decimal("4.10")))
        self.assertEqual(source.source_url, CASH_2025_UNCHANGED_ES)
        self.assertEqual(http.calls, [MEDIA_2025, CASH_2025_UNCHANGED_ES])

    def test_lower_without_printed_basis_points_uses_prior_year_es_clause_decision(self) -> None:
        http = cash_pages()
        source = CashRateAdapter(client=http).collect([self.cash_event(2025, 2, 18)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.10"), Decimal("4.35")))
        self.assertEqual(source.source_url, CASH_2025_LOWER_NO_BP)
        self.assertIn(CASH_2024_UNCHANGED_ES, result.evidence)
        self.assertEqual(
            http.calls,
            [MEDIA_2025, CASH_2025_LOWER_NO_BP, MEDIA_2024, CASH_2024_UNCHANGED_ES],
        )

    def test_second_sentence_es_balances_clause_is_supported(self) -> None:
        http = cash_pages()
        body = fixture("mr-26-30.html").replace(
            b"to 4.85 per cent.</p>",
            (
                b"to 4.85 per cent. It also increased the interest rate on Exchange "
                b"Settlement balances by 25 basis points to 4.75 per cent.</p>"
            ),
            1,
        )
        http.set(CASH_RAISED, body)
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 11, 3)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.85"), Decimal("4.60")))

    def test_missing_prior_year_index_leaves_previous_blank_without_blocking_actual(self) -> None:
        http = cash_pages()
        del http.pages[MEDIA_2025]
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 2, 3)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("3.85"), None))
        self.assertIn("prior-year decision index unavailable", result.evidence)
        self.assertIn("previous left blank", result.evidence)

    def test_missing_prior_statement_leaves_previous_blank_without_blocking_actual(self) -> None:
        http = cash_pages()
        del http.pages[CASH_RAISED_PREVIOUS]
        source = CashRateAdapter(client=http).collect([self.cash_event(2026, 11, 3)])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("4.85"), None))
        self.assertIn("previous left blank", result.evidence)

    def test_financial_prior_yoy_missing_leaves_only_previous_yoy_blank(self) -> None:
        http = financial_pages()
        del http.pages[FIN_PREVIOUS]
        source = FinancialAggregatesAdapter(client=http).collect(self.financial_events())
        by_name = {result.indicator.name: result for result in source.results}
        self.assertEqual(
            (by_name[HOUSING_CREDIT].actual, by_name[HOUSING_CREDIT].previous),
            (Decimal("0.4"), Decimal("0.4")),
        )
        self.assertEqual(
            (by_name[PRIVATE_CREDIT_MOM].actual, by_name[PRIVATE_CREDIT_MOM].previous),
            (Decimal("0.4"), Decimal("0.6")),
        )
        self.assertEqual(
            (by_name[PRIVATE_CREDIT_YOY].actual, by_name[PRIVATE_CREDIT_YOY].previous),
            (Decimal("8.1"), None),
        )
        self.assertIn("previous left blank", by_name[PRIVATE_CREDIT_YOY].evidence)

    def test_commodity_prior_missing_leaves_previous_blank_without_blocking_actual(self) -> None:
        http = commodity_pages()
        del http.pages[COMMODITY_PREVIOUS]
        source = CommodityPricesAdapter(client=http).collect([self.commodity_event()])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("8.1"), None))
        self.assertIn("previous left blank", result.evidence)

    def test_support_metadata_and_exact_registration(self) -> None:
        registry = AdapterRegistry()
        register_adapters(registry)
        events = [
            *self.financial_events(),
            self.commodity_event(),
            self.cash_event(2026, 12, 8),
        ]
        for event in events:
            registration = registry.for_event(event)
            self.assertIsNotNone(registration)
            self.assertEqual(registration.source, Indicator.Source.RBA)
        self.assertEqual(set(SUPPORTED_INDICATORS), set(EXCLUDED_SERIES))
        self.assertIn(
            "Australian-dollar commodity-price changes", EXCLUDED_SERIES[COMMODITY_PRICES]
        )

    def test_collector_due_queue_and_atomic_financial_rollback(self) -> None:
        http = financial_pages()
        events = self.financial_events(consensus=Decimal("0.5"))
        duplicate = (
            b'<tr><th scope="row">Total credit</th><td>9</td><td>9</td>'
            b"<td></td><td>9</td><td>9</td></tr>"
        )
        http.set(
            FIN_CURRENT, fixture("fin-agg-1026.html").replace(b"</tbody>", duplicate + b"</tbody>")
        )
        registry = AdapterRegistry()
        register_adapters(registry, client=http)
        collector = Collector(registry)
        release_at = events[0].release_at

        self.assertEqual(collector.eligible_events(now=release_at + timedelta(seconds=119)), [])
        self.assertEqual(len(collector.eligible_events(now=release_at + timedelta(minutes=2))), 3)
        report = collector.run(now=release_at + timedelta(minutes=2))
        self.assertEqual((report.failed_count, report.event_count), (1, 3))
        for event in events:
            event.refresh_from_db()
            self.assertIsNone(event.actual)
            self.assertIsNone(event.previous)
            self.assertEqual(event.consensus, Decimal("0.5"))
        self.assertEqual(FetchAttempt.objects.filter(outcome="succeeded").count(), 0)

    def test_collector_integration_revision_idempotence_consensus_and_evidence(self) -> None:
        pages = {}
        for fake in (financial_pages(), commodity_pages(), cash_pages()):
            pages.update(fake.pages)
        http = FakeHttpClient(pages)
        events = self.financial_events(consensus=Decimal("0.5"))
        commodity = self.commodity_event(consensus=Decimal("8.0"))
        cash = self.cash_event(2026, 12, 8, consensus=Decimal("4.85"))
        registry = AdapterRegistry()
        register_adapters(registry, client=http)
        collector = Collector(registry)

        report = collector.run(now=NOW)
        self.assertEqual((report.succeeded_count, report.event_count), (3, 5))
        expected = {
            HOUSING_CREDIT: (Decimal("0.4"), Decimal("0.4")),
            PRIVATE_CREDIT_MOM: (Decimal("0.4"), Decimal("0.6")),
            PRIVATE_CREDIT_YOY: (Decimal("8.1"), Decimal("8.4")),
            COMMODITY_SDR_YOY: (Decimal("8.1"), Decimal("12.5")),
            CASH_RATE_TARGET: (Decimal("4.85"), Decimal("4.85")),
        }
        for event in [*events, commodity, cash]:
            event.refresh_from_db()
            self.assertEqual((event.actual, event.previous), expected[event.indicator.name])
            self.assertIsNotNone(event.consensus)
        self.assertEqual(FetchAttempt.objects.count(), 5)
        self.assertEqual(ResultRevision.objects.count(), 10)
        self.assertIn(
            COMMODITY_PREVIOUS, commodity.collection_state.event.fetch_attempts.first().notes
        )

        call_count = len(http.calls)
        self.assertEqual(collector.run(now=NOW).event_count, 0)
        self.assertEqual(len(http.calls), call_count)
        self.assertEqual(FetchAttempt.objects.count(), 5)

        http.set(
            FIN_CURRENT,
            fixture("fin-agg-1026.html").replace(
                b'<th scope="row">Total credit</th><td>0.6</td><td>0.4</td>',
                b'<th scope="row">Total credit</th><td>0.6</td><td>0.5</td>',
            ),
        )
        revised = collector.run(now=NOW + timedelta(days=1), reconcile=True)
        self.assertEqual(revised.updated_count, 1)
        self.credit_mom.events.first().refresh_from_db()
        event = self.credit_mom.events.first()
        self.assertEqual(event.actual, Decimal("0.5"))
        self.assertEqual(event.consensus, Decimal("0.5"))
        revision = event.revisions.first()
        self.assertEqual(
            (revision.field, revision.old_value, revision.new_value),
            ("actual", Decimal("0.4"), Decimal("0.5")),
        )

    def test_blank_previous_never_clears_an_existing_value(self) -> None:
        http = commodity_pages()
        index_without_previous = fixture("commodity-index-2026.html").replace(
            b'<p><a href="/statistics/frequency/commodity-prices/2026/icp-1026.html">'
            b"October 2026</a></p>",
            b"",
        )
        http.set(COMMODITY_INDEX, index_without_previous)
        event = self.commodity_event(previous=Decimal("99.9"), consensus=Decimal("8.0"))
        registry = AdapterRegistry()
        register_adapters(registry, client=http)

        report = Collector(registry).run(now=NOW)
        self.assertEqual(report.failed_count, 0)
        event.refresh_from_db()
        self.assertEqual(event.actual, Decimal("8.1"))
        self.assertEqual(event.previous, Decimal("99.9"))
        self.assertEqual(event.consensus, Decimal("8.0"))
        self.assertIn("previous left blank", event.fetch_attempts.first().notes)
