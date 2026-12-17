"""Deterministic CAL-23 document adapter tests; publisher I/O is in memory."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from django.test import TestCase

from .adapters.cotality import HVI_MOM, HomeValueIndexAdapter
from .adapters.cotality import register_adapters as register_cotality
from .adapters.nab import CONDITIONS, CONFIDENCE, MonthlyBusinessSurveyAdapter
from .adapters.nab import register_adapters as register_nab
from .collector import AdapterRegistry, CollectionFetchError, Collector
from .http import HttpError, HttpResponse
from .models import Event, FetchAttempt, Indicator, ResultRevision

FIXTURES = Path(__file__).parent / "fixtures"
SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
RETRIEVED_AT = datetime(2026, 12, 16, 1, 1, tzinfo=UTC)

NAB_INDEX = "https://www.nab.com.au/business/insights/economic-commentary"
NAB_ARTICLE = NAB_INDEX + "/nab-monthly-business-survey-november-2026"
NAB_PDF = "https://news.nab.com.au/content/dam/nab-news/documents/economics/fixture-survey.pdf"
COTALITY_INDEX = "https://www.cotality.com/au/insights/all-insights"
COTALITY_PAGE_TWO = COTALITY_INDEX + "?ba5addbd_page=2"
COTALITY_ARTICLE = (
    "https://www.cotality.com/au/insights/articles/australian-home-values-november-fixture"
)
COTALITY_PDF = "https://discover.cotality.com/hubfs/Article-Reports/fixture-hvi.pdf"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeHttpClient:
    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = dict(pages)
        self.calls: list[str] = []

    @classmethod
    def from_fixtures(cls, pages: dict[str, str]) -> FakeHttpClient:
        return cls({url: fixture(name) for url, name in pages.items()})

    def get(self, url: str, **kwargs) -> HttpResponse:
        self.calls.append(url)
        if url not in self.pages:
            raise HttpError(f"HTTP 403 from {url}")
        return HttpResponse(url, 200, {}, self.pages[url], RETRIEVED_AT)

    def set(self, url: str, body: bytes | str) -> None:
        self.pages[url] = body.encode() if isinstance(body, str) else body


def document_pages() -> FakeHttpClient:
    return FakeHttpClient.from_fixtures(
        {
            NAB_INDEX: "nab/index.html",
            NAB_ARTICLE: "nab/article.html",
            NAB_PDF: "nab/november-2026.pdf",
            COTALITY_INDEX: "cotality/index.html",
            COTALITY_ARTICLE: "cotality/article.html",
            COTALITY_PDF: "cotality/december-2026.pdf",
        }
    )


class DocumentPublisherAdapterTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.conditions = cls.indicator(CONDITIONS, Indicator.Source.NAB)
        cls.confidence = cls.indicator(CONFIDENCE, Indicator.Source.NAB)
        cls.cotality = cls.indicator(HVI_MOM, Indicator.Source.COTALITY, measure="mom", unit="%")

    @staticmethod
    def indicator(
        name: str,
        source: str,
        *,
        measure: str = "level",
        unit: str = "index",
    ) -> Indicator:
        return Indicator.objects.create(
            name=name,
            frequency=Indicator.Frequency.MONTHLY,
            measure=measure,
            unit=unit,
            source=source,
            source_release=(
                "NAB Monthly Business Survey"
                if source == Indicator.Source.NAB
                else "Cotality Home Value Index"
            ),
        )

    @staticmethod
    def event(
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

    def nab_events(self, **values) -> list[Event]:
        released = datetime(2026, 12, 8, 11, 30, tzinfo=SYDNEY)
        return [
            self.event(indicator, date(2026, 11, 1), released, **values)
            for indicator in (self.conditions, self.confidence)
        ]

    def cotality_event(self, **values) -> Event:
        return self.event(
            self.cotality,
            date(2026, 11, 1),
            datetime(2026, 12, 1, 0, 1, tzinfo=SYDNEY),
            **values,
        )

    @staticmethod
    def registry(http: FakeHttpClient) -> AdapterRegistry:
        registry = AdapterRegistry()
        register_nab(registry, client=http)
        register_cotality(registry, client=http)
        return registry

    def test_nab_discovers_pdf_and_reads_current_table_revised_previous(self) -> None:
        http = document_pages()
        source = MonthlyBusinessSurveyAdapter(client=http).collect(self.nab_events())
        by_name = {result.indicator.name: result for result in source.results}

        self.assertEqual(
            (by_name[CONDITIONS].actual, by_name[CONDITIONS].previous),
            (Decimal("3"), Decimal("6")),
        )
        self.assertEqual(
            (by_name[CONFIDENCE].actual, by_name[CONFIDENCE].previous),
            (Decimal("-3"), Decimal("-2")),
        )
        self.assertEqual(source.source_url, NAB_PDF)
        self.assertEqual(source.retrieved_at, RETRIEVED_AT)
        self.assertEqual(source.parser_version, "nab-monthly-business-survey-v1")
        self.assertIn("potentially revised prior figure", by_name[CONDITIONS].evidence)
        self.assertIn("atomically", source.notes)
        self.assertEqual(http.calls, [NAB_INDEX, NAB_ARTICLE, NAB_PDF])

    def test_nab_single_indicator_does_not_require_unrequested_row(self) -> None:
        http = document_pages()
        http.set(
            NAB_PDF,
            fixture("nab/november-2026.pdf").replace(
                b"Business confidence", b"Business confidXXXX"
            ),
        )
        conditions = self.nab_events()[0]
        source = MonthlyBusinessSurveyAdapter(client=http).collect([conditions])
        self.assertEqual(len(source.results), 1)
        self.assertEqual(source.results[0].actual, Decimal("3"))

    def test_nab_rejects_wrong_period_table_basis_scope_and_release(self) -> None:
        events = self.nab_events()
        original = fixture("nab/november-2026.pdf")
        cases = (
            ("wrong survey month", b"November 2026", b"December 2026", "PDF title"),
            ("wrong release", b"8 December 2026", b"9 December 2026", "release/embargo date"),
            ("missing Australia", b"Australia", b"AustraXXX", "Australia/national scope"),
            (
                "wrong seasonal basis",
                b"All data seasonally adjusted",
                b"All data seasonalXX adjusted",
                "seasonally adjusted",
            ),
            ("wrong table", b"Table 1:", b"Table 9:", "Table 1 caption"),
            ("wrong columns", b"Nov-26", b"Oct-26", "month columns"),
            ("wrong units", b"Net balance", b"Net balancX", "row is not unambiguous"),
        )
        for label, old, new, error in cases:
            with self.subTest(label):
                http = document_pages()
                http.set(NAB_PDF, original.replace(old, new))
                with self.assertRaisesRegex(CollectionFetchError, error):
                    MonthlyBusinessSurveyAdapter(client=http).collect(events)

    def test_nab_unavailable_discovery_document_and_cross_host_links_fail_closed(self) -> None:
        events = self.nab_events()
        with self.subTest("missing index entry"):
            http = document_pages()
            http.set(NAB_INDEX, "<html><body>No matching report</body></html>")
            with self.assertRaisesRegex(CollectionFetchError, "no accessible survey article"):
                MonthlyBusinessSurveyAdapter(client=http).collect(events)
            self.assertEqual(http.calls, [NAB_INDEX])
        with self.subTest("restricted document"):
            http = document_pages()
            del http.pages[NAB_PDF]
            with self.assertRaisesRegex(CollectionFetchError, "HTTP 403"):
                MonthlyBusinessSurveyAdapter(client=http).collect(events)
            self.assertEqual(http.calls, [NAB_INDEX, NAB_ARTICLE, NAB_PDF])
        with self.subTest("cross host"):
            http = document_pages()
            http.set(
                NAB_ARTICLE,
                fixture("nab/article.html").replace(
                    b"https://news.nab.com.au", b"https://evil.example"
                ),
            )
            with self.assertRaisesRegex(CollectionFetchError, "expected publisher hosts"):
                MonthlyBusinessSurveyAdapter(client=http).collect(events)
            self.assertEqual(http.calls, [NAB_INDEX, NAB_ARTICLE])
        with self.subTest("malformed PDF"):
            http = document_pages()
            http.set(NAB_PDF, b"%PDF-not-a-readable-document")
            with self.assertRaisesRegex(CollectionFetchError, "could not be parsed"):
                MonthlyBusinessSurveyAdapter(client=http).collect(events)

    def test_nab_request_validation_happens_before_network(self) -> None:
        http = document_pages()
        with self.assertRaisesRegex(CollectionFetchError, "no events"):
            MonthlyBusinessSurveyAdapter(client=http).collect([])
        events = self.nab_events()
        events[1].release_at = events[1].release_at + timedelta(days=1)
        with self.assertRaisesRegex(CollectionFetchError, "mixed release dates"):
            MonthlyBusinessSurveyAdapter(client=http).collect(events)
        self.assertFalse(http.calls)

    def test_cotality_discovers_article_pdf_and_original_previous_vintage(self) -> None:
        http = document_pages()
        source = HomeValueIndexAdapter(client=http).collect([self.cotality_event()])
        result = source.results[0]

        self.assertEqual((result.actual, result.previous), (Decimal("-1.7"), Decimal("-1.2")))
        self.assertNotEqual(result.previous, Decimal("-1.4"))
        self.assertIn("original vintage", result.evidence)
        self.assertIn("publication month", source.notes)
        self.assertEqual(source.source_url, COTALITY_PDF)
        self.assertEqual(source.parser_version, "cotality-home-value-index-v1")
        self.assertEqual(http.calls, [COTALITY_INDEX, COTALITY_ARTICLE, COTALITY_PDF])

    def test_cotality_accepts_flat_month_with_explicit_zero(self) -> None:
        http = document_pages()
        http.set(
            COTALITY_ARTICLE,
            fixture("cotality/article.html").replace(
                b"fell 1.7% in November.", b"was flat in November (0.0%)."
            ),
        )
        http.set(
            COTALITY_PDF,
            fixture("cotality/december-2026.pdf").replace(b"National -1.7%", b"National 0.0%"),
        )
        result = HomeValueIndexAdapter(client=http).collect([self.cotality_event()]).results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("0.0"), Decimal("-1.2")))

    def test_cotality_does_not_infer_zero_from_qualitative_flat_wording(self) -> None:
        http = document_pages()
        http.set(
            COTALITY_ARTICLE,
            fixture("cotality/article.html").replace(
                b"fell 1.7% in November.", b"was flat in November."
            ),
        )
        with self.assertRaisesRegex(CollectionFetchError, "one unambiguous Cotality HVI article"):
            HomeValueIndexAdapter(client=http).collect([self.cotality_event()])

    def test_cotality_blank_previous_does_not_block_actual(self) -> None:
        http = document_pages()
        http.set(COTALITY_PDF, fixture("cotality/december-2026-no-previous.pdf"))
        result = HomeValueIndexAdapter(client=http).collect([self.cotality_event()]).results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("-1.7"), None))
        self.assertIn("previous is blank", result.evidence)

    def test_cotality_reversed_vintage_labels_leave_previous_blank(self) -> None:
        http = document_pages()
        http.set(
            COTALITY_PDF,
            fixture("cotality/december-2026.pdf").replace(
                b"Oct 26 vintage Nov 26 vintage", b"Nov 26 vintage Oct 26 vintage"
            ),
        )
        result = HomeValueIndexAdapter(client=http).collect([self.cotality_event()]).results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("-1.7"), None))
        self.assertNotEqual(result.previous, Decimal("-1.4"))

    def test_cotality_follows_discovered_pagination_link(self) -> None:
        http = document_pages()
        http.set(
            COTALITY_INDEX,
            '<html><body><a rel="next" href="?ba5addbd_page=2">Next Page</a></body></html>',
        )
        http.set(COTALITY_PAGE_TWO, fixture("cotality/index.html"))
        result = HomeValueIndexAdapter(client=http).collect([self.cotality_event()]).results[0]
        self.assertEqual(result.actual, Decimal("-1.7"))
        self.assertEqual(
            http.calls, [COTALITY_INDEX, COTALITY_PAGE_TWO, COTALITY_ARTICLE, COTALITY_PDF]
        )

    def test_cotality_rejects_period_embargo_table_and_headline_mismatches(self) -> None:
        event = self.cotality_event()
        original = fixture("cotality/december-2026.pdf")
        cases = (
            ("wrong cover", b"December 2026", b"November 2026", "cover month"),
            ("wrong reference", b"30 November 2026", b"29 November 2026", "reference date"),
            ("wrong embargo day", b"1st December 2026", b"2nd December 2026", "embargo date"),
            ("wrong embargo time", b"0:01am", b"0:02am", "embargo time"),
            ("missing embargo time", b"0:01am", b"0;01am", "one unambiguous embargo time"),
            (
                "wrong table",
                b"Month Quarter Annual Total return Median value",
                b"Month Quarter YTD Annual Total return Median value",
                "National Month value",
            ),
            ("headline mismatch", b"National -1.7%", b"National -1.8%", "movements differ"),
        )
        for label, old, new, error in cases:
            with self.subTest(label):
                http = document_pages()
                http.set(COTALITY_PDF, original.replace(old, new, 1))
                with self.assertRaisesRegex(CollectionFetchError, error):
                    HomeValueIndexAdapter(client=http).collect([event])

    def test_cotality_unavailable_discovery_access_and_malformed_pdf_fail_closed(self) -> None:
        event = self.cotality_event()
        with self.subTest("missing discovery"):
            http = document_pages()
            http.set(COTALITY_INDEX, "<html><body>No article cards</body></html>")
            with self.assertRaisesRegex(CollectionFetchError, "one unambiguous Cotality HVI"):
                HomeValueIndexAdapter(client=http).collect([event])
            self.assertEqual(http.calls, [COTALITY_INDEX])
        with self.subTest("restricted article"):
            http = document_pages()
            del http.pages[COTALITY_ARTICLE]
            with self.assertRaisesRegex(CollectionFetchError, "HTTP 403"):
                HomeValueIndexAdapter(client=http).collect([event])
        with self.subTest("restricted document"):
            http = document_pages()
            del http.pages[COTALITY_PDF]
            with self.assertRaisesRegex(CollectionFetchError, "HTTP 403"):
                HomeValueIndexAdapter(client=http).collect([event])
        with self.subTest("malformed PDF"):
            http = document_pages()
            http.set(COTALITY_PDF, b"not-a-pdf")
            with self.assertRaisesRegex(CollectionFetchError, "not a PDF"):
                HomeValueIndexAdapter(client=http).collect([event])

    def test_exact_registration(self) -> None:
        registry = self.registry(document_pages())
        for event in [*self.nab_events(), self.cotality_event()]:
            registration = registry.for_event(event)
            self.assertIsNotNone(registration)
            self.assertEqual(registration.source, event.indicator.source)

    def test_collector_revision_idempotence_consensus_and_blank_previous(self) -> None:
        http = document_pages()
        http.set(COTALITY_PDF, fixture("cotality/december-2026-no-previous.pdf"))
        conditions, confidence = self.nab_events(
            previous=Decimal("5"), consensus=Decimal("2.5"), notes="keep nab"
        )
        cotality = self.cotality_event(
            previous=Decimal("-0.9"), consensus=Decimal("-1.5"), notes="keep cotality"
        )
        events = [conditions, confidence, cotality]
        schedules = {event.pk: event.release_at for event in events}
        collector = Collector(self.registry(http))

        report = collector.run(now=NOW)
        self.assertEqual((report.succeeded_count, report.event_count), (2, 3))
        conditions.refresh_from_db()
        confidence.refresh_from_db()
        cotality.refresh_from_db()
        self.assertEqual((conditions.actual, conditions.previous), (Decimal("3"), Decimal("6")))
        self.assertEqual((confidence.actual, confidence.previous), (Decimal("-3"), Decimal("-2")))
        self.assertEqual((cotality.actual, cotality.previous), (Decimal("-1.7"), Decimal("-0.9")))
        self.assertEqual(conditions.consensus, Decimal("2.5"))
        self.assertEqual(cotality.consensus, Decimal("-1.5"))
        self.assertEqual((conditions.notes, cotality.notes), ("keep nab", "keep cotality"))
        self.assertTrue(all(event.release_at == schedules[event.pk] for event in events))
        self.assertEqual(FetchAttempt.objects.count(), 3)
        previous_revision = conditions.revisions.get(field="previous")
        self.assertEqual(
            (previous_revision.old_value, previous_revision.new_value),
            (Decimal("5"), Decimal("6")),
        )

        call_count = len(http.calls)
        self.assertEqual(collector.run(now=NOW).event_count, 0)
        self.assertEqual(len(http.calls), call_count)
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(FetchAttempt.objects.count(), 3)

        nab_pdf = http.pages[NAB_PDF].replace(b"(3) Tj", b"(4) Tj", 1)
        http.set(NAB_PDF, nab_pdf)
        http.set(
            COTALITY_PDF,
            fixture("cotality/december-2026-no-previous.pdf").replace(b"-1.7%", b"-1.8%"),
        )
        http.set(
            COTALITY_ARTICLE,
            fixture("cotality/article.html").replace(b"1.7%", b"1.8%"),
        )
        revised = collector.run(now=NOW + timedelta(days=1), reconcile=True)
        self.assertEqual(revised.updated_count, 2)
        conditions.refresh_from_db()
        cotality.refresh_from_db()
        self.assertEqual(conditions.actual, Decimal("4"))
        self.assertEqual(cotality.actual, Decimal("-1.8"))
        self.assertEqual(cotality.previous, Decimal("-0.9"))
        self.assertEqual(ResultRevision.objects.filter(field="consensus").count(), 0)

    def test_nab_changed_row_rolls_back_both_existing_values(self) -> None:
        http = document_pages()
        http.set(
            NAB_PDF,
            fixture("nab/november-2026.pdf").replace(
                b"Business confidence", b"Business confidXXXX"
            ),
        )
        events = self.nab_events(
            actual=Decimal("2"), previous=Decimal("1"), consensus=Decimal("2.5")
        )
        report = Collector(self.registry(http)).run(now=NOW)

        self.assertEqual((report.failed_count, report.event_count), (1, 2))
        for event in events:
            event.refresh_from_db()
            self.assertEqual(event.actual, Decimal("2"))
            self.assertEqual(event.previous, Decimal("1"))
            self.assertEqual(event.consensus, Decimal("2.5"))
        self.assertEqual(FetchAttempt.objects.filter(outcome="succeeded").count(), 0)
