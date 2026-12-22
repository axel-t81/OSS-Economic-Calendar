"""Publisher-derived CAL-22 adapter tests; all HTTP is deterministic and in memory."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from django.test import TestCase

from .adapters.ai_group import (
    AII_RELEASE,
    CONSTRUCTION_INDEX,
    INDUSTRY_INDEX,
    AustralianIndustryIndexAdapter,
)
from .adapters.ai_group import register_adapters as register_ai_group
from .adapters.anz import JOB_ADS_MOM, JOB_ADS_RELEASE, JobAdsAdapter
from .adapters.anz import register_adapters as register_anz
from .adapters.westpac import (
    LEADING_ANNUALISED,
    SENTIMENT_INDEX,
    SENTIMENT_RELEASE,
    ConsumerSentimentAdapter,
)
from .adapters.westpac import register_adapters as register_westpac
from .collector import AdapterRegistry, CollectionFetchError, Collector
from .http import HttpError, HttpResponse
from .models import Event, FetchAttempt, Indicator, ResultRevision

FIXTURES = Path(__file__).parent / "fixtures"
SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
RETRIEVED_AT = datetime(2026, 12, 16, 1, 1, tzinfo=UTC)

WESTPAC_TOPIC = "https://www.westpaciq.com.au/topic.consumersentiment"
WESTPAC_ARTICLE = "https://www.westpaciq.com.au/economics/2026/12/consumer-sentiment-december-2026"
ANZ_ARCHIVE = "https://www.anz.com.au/newsroom/media/archive/"
ANZ_YEAR = "https://www.anz.com.au/newsroom/media/archive/2026/"
ANZ_DECEMBER = "https://www.anz.com.au/newsroom/media/2026/december/job-ads-eased/"
ANZ_OCTOBER = "https://www.anz.com.au/newsroom/media/2026/october/job-ads-up-again/"
ANZ_AUGUST = "https://www.anz.com.au/newsroom/media/2026/august/job-ads-rise/"
ANZ_JULY = "https://www.anz.com.au/newsroom/media/2026/july/job-ads-broadly-flat-in-june/"
ANZ_DUPLICATE = "https://www.anz.com.au/newsroom/media/2026/june/small-uptick-in-job-ads-in-may/"
AI_GROUP_INDEX = (
    "https://www.australianindustrygroup.com.au/news-insights/research-economics/"
    "australian-industry-index/"
)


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
            raise HttpError(f"HTTP 404 from {url}")
        return HttpResponse(url, 200, {}, self.pages[url], RETRIEVED_AT)

    def set(self, url: str, body: bytes | str) -> None:
        self.pages[url] = body.encode() if isinstance(body, str) else body


def private_pages() -> FakeHttpClient:
    return FakeHttpClient.from_fixtures(
        {
            WESTPAC_TOPIC: "westpac/topic.html",
            WESTPAC_ARTICLE: "westpac/december.html",
            ANZ_ARCHIVE: "anz/archive.html",
            ANZ_YEAR: "anz/archive-2026.html",
            ANZ_DECEMBER: "anz/december.html",
            ANZ_OCTOBER: "anz/october.html",
            ANZ_AUGUST: "anz/august.html",
            ANZ_JULY: "anz/july.html",
            ANZ_DUPLICATE: "anz/june-duplicate.html",
            AI_GROUP_INDEX: "ai_group/november.html",
        }
    )


class PrivatePublisherAdapterTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.westpac = cls.indicator(
            SENTIMENT_INDEX,
            Indicator.Source.WESTPAC_MI,
            SENTIMENT_RELEASE,
            measure="level",
            unit="index",
        )
        cls.leading = cls.indicator(
            LEADING_ANNUALISED,
            Indicator.Source.WESTPAC_MI,
            "Westpac-Melbourne Institute Leading Index of Economic Activity",
            measure="6m_ann",
        )
        cls.anz = cls.indicator(JOB_ADS_MOM, Indicator.Source.ANZ, JOB_ADS_RELEASE)
        cls.industry = cls.indicator(
            INDUSTRY_INDEX,
            Indicator.Source.AI_GROUP,
            AII_RELEASE,
            measure="level",
            unit="index",
        )
        cls.construction = cls.indicator(
            CONSTRUCTION_INDEX,
            Indicator.Source.AI_GROUP,
            AII_RELEASE,
            measure="level",
            unit="index",
        )

    @staticmethod
    def indicator(
        name: str,
        source: str,
        source_release: str,
        *,
        measure: str = "mom",
        unit: str = "%",
    ) -> Indicator:
        return Indicator.objects.create(
            name=name,
            frequency=Indicator.Frequency.MONTHLY,
            measure=measure,
            unit=unit,
            source=source,
            source_release=source_release,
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

    def westpac_event(self, **values) -> Event:
        return self.event(
            self.westpac,
            date(2026, 12, 1),
            datetime(2026, 12, 15, 10, 30, tzinfo=SYDNEY),
            **values,
        )

    def anz_event(
        self,
        period: date = date(2026, 11, 1),
        release_at: datetime = datetime(2026, 12, 7, 11, 30, tzinfo=SYDNEY),
        **values,
    ) -> Event:
        return self.event(self.anz, period, release_at, **values)

    def ai_group_events(self, **values) -> list[Event]:
        released = datetime(2026, 12, 2, 9, 0, tzinfo=SYDNEY)
        return [
            self.event(indicator, date(2026, 11, 1), released, **values)
            for indicator in (self.industry, self.construction)
        ]

    @staticmethod
    def registry(http: FakeHttpClient) -> AdapterRegistry:
        registry = AdapterRegistry()
        register_westpac(registry, client=http)
        register_anz(registry, client=http)
        register_ai_group(registry, client=http)
        return registry

    def test_westpac_discovers_topic_article_and_reads_explicit_levels(self) -> None:
        http = private_pages()
        source = ConsumerSentimentAdapter(client=http).collect([self.westpac_event()])

        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("83.5"), Decimal("78.2")))
        self.assertEqual(source.source_url, WESTPAC_ARTICLE)
        self.assertEqual(source.retrieved_at, RETRIEVED_AT)
        self.assertEqual(source.parser_version, "westpac-consumer-sentiment-v1")
        self.assertIn("same lead explicitly prints November's level", result.evidence)
        self.assertEqual(http.calls, [WESTPAC_TOPIC, WESTPAC_ARTICLE])

    def test_westpac_missing_previous_does_not_block_actual(self) -> None:
        http = private_pages()
        http.set(
            WESTPAC_ARTICLE,
            fixture("westpac/december.html").replace(
                b" from an extremely weak 78.2 in November", b""
            ),
        )
        source = ConsumerSentimentAdapter(client=http).collect([self.westpac_event()])
        result = source.results[0]
        self.assertEqual((result.actual, result.previous), (Decimal("83.5"), None))
        self.assertIn("previous left blank", result.evidence)

    def test_westpac_accepts_observed_lead_wording_variants(self) -> None:
        original = (
            "The Westpac–Melbourne Institute Consumer Sentiment Index rose 6.7% "
            "to 83.5 in December from an extremely weak 78.2 in November."
        ).encode()
        variants = (
            "The Westpac–Melbourne Institute Consumer Sentiment Index edged 6.7% higher "
            "to 83.5 in December from 78.2 in November.",
            "The Westpac–Melbourne Institute Consumer Sentiment Index fell heavily in "
            "December, declining 6.7% to 83.5 from 78.2 in November.",
            "The Westpac Melbourne Institute Consumer Sentiment Index increased by 6.7%, "
            "from 78.2 in November to 83.5 in December.",
            "The Westpac–Melbourne Institute Consumer Sentiment Index rose 6.7 per cent "
            "to 83.5 in December from 78.2 in November.",
        )
        event = self.westpac_event()
        for sentence in variants:
            with self.subTest(sentence=sentence):
                http = private_pages()
                http.set(
                    WESTPAC_ARTICLE,
                    fixture("westpac/december.html").replace(original, sentence.encode()),
                )
                result = ConsumerSentimentAdapter(client=http).collect([event])
                self.assertEqual(
                    (result.results[0].actual, result.results[0].previous),
                    (Decimal("83.5"), Decimal("78.2")),
                )

    def test_westpac_missing_delayed_and_ambiguous_articles_fail_without_guessing(self) -> None:
        event = self.westpac_event()
        with self.subTest("missing"):
            http = private_pages()
            http.set(
                WESTPAC_TOPIC,
                fixture("westpac/topic.html").replace(
                    b"2026-12-15T10:30:47.635+11:00", b"2026-11-15T10:30:47.635+11:00"
                ),
            )
            with self.assertRaisesRegex(CollectionFetchError, "has no Consumer Sentiment article"):
                ConsumerSentimentAdapter(client=http).collect([event])
            self.assertEqual(http.calls, [WESTPAC_TOPIC])
        with self.subTest("ambiguous"):
            http = private_pages()
            http.set(
                WESTPAC_TOPIC,
                fixture("westpac/topic.html").replace(
                    b"2026-11-10T10:39:18.978+11:00", b"2026-12-15T11:39:18.978+11:00"
                ),
            )
            with self.assertRaisesRegex(CollectionFetchError, "ambiguous Westpac"):
                ConsumerSentimentAdapter(client=http).collect([event])
            self.assertEqual(http.calls, [WESTPAC_TOPIC])

    def test_westpac_rejects_wrong_month_changed_markup_and_leading_basis(self) -> None:
        event = self.westpac_event()
        for label, original, replacement, error in (
            ("wrong month", b"in December from", b"in October from", "expected one Westpac"),
            ("changed markup", b'class="lead"', b'class="summary"', "expected one Westpac"),
        ):
            with self.subTest(label):
                http = private_pages()
                http.set(
                    WESTPAC_ARTICLE, fixture("westpac/december.html").replace(original, replacement)
                )
                with self.assertRaisesRegex(CollectionFetchError, error):
                    ConsumerSentimentAdapter(client=http).collect([event])
        http = private_pages()
        leading = self.event(
            self.leading,
            date(2026, 11, 1),
            datetime(2026, 12, 16, 10, 30, tzinfo=SYDNEY),
        )
        with self.assertRaisesRegex(CollectionFetchError, "unsupported indicator"):
            ConsumerSentimentAdapter(client=http).collect([leading])
        self.assertFalse(http.calls)

    def test_anz_uses_headline_mom_not_trend_or_annual_and_allows_no_previous(self) -> None:
        http = private_pages()
        source = JobAdsAdapter(client=http).collect([self.anz_event()])
        result = source.results[0]

        self.assertEqual((result.actual, result.previous), (Decimal("-3.2"), None))
        self.assertNotEqual(result.actual, Decimal("12.1"))
        self.assertNotEqual(result.actual, Decimal("12.9"))
        self.assertEqual(source.source_url, ANZ_DECEMBER)
        self.assertIn("no numeric prior-month headline movement", result.evidence)
        self.assertEqual(http.calls, [ANZ_ARCHIVE, ANZ_YEAR, ANZ_DECEMBER])

    def test_anz_reads_both_revised_previous_syntaxes_and_per_cent_units(self) -> None:
        cases = (
            (
                self.anz_event(
                    period=date(2026, 9, 1),
                    release_at=datetime(2026, 10, 6, 11, 30, tzinfo=SYDNEY),
                ),
                ANZ_OCTOBER,
                Decimal("2.2"),
                Decimal("2.6"),
            ),
            (
                self.anz_event(
                    period=date(2026, 7, 1),
                    release_at=datetime(2026, 8, 4, 11, 30, tzinfo=SYDNEY),
                ),
                ANZ_AUGUST,
                Decimal("0.8"),
                Decimal("-0.1"),
            ),
        )
        for event, url, actual, previous in cases:
            with self.subTest(url=url):
                http = private_pages()
                result = JobAdsAdapter(client=http).collect([event]).results[0]
                self.assertEqual((result.actual, result.previous), (actual, previous))
                self.assertIn("explicitly prints the revised", result.evidence)
                self.assertEqual(http.calls, [ANZ_ARCHIVE, ANZ_YEAR, url])

    def test_anz_identical_duplicate_archive_articles_form_one_observation(self) -> None:
        http = private_pages()
        event = self.anz_event(
            period=date(2026, 6, 1),
            release_at=datetime(2026, 7, 6, 11, 30, tzinfo=SYDNEY),
        )
        source = JobAdsAdapter(client=http).collect([event])
        result = source.results[0]

        self.assertEqual((result.actual, result.previous), (Decimal("-0.2"), Decimal("2.0")))
        self.assertEqual(source.source_url, ANZ_JULY)
        self.assertIn("Identical duplicate archive content", result.evidence)
        self.assertEqual(http.calls, [ANZ_ARCHIVE, ANZ_YEAR, ANZ_JULY, ANZ_DUPLICATE])

    def test_anz_conflicting_duplicate_articles_fail_closed(self) -> None:
        http = private_pages()
        http.set(
            ANZ_DUPLICATE,
            fixture("anz/june-duplicate.html").replace(b"fell 0.2%", b"fell 0.3%", 1),
        )
        event = self.anz_event(
            period=date(2026, 6, 1),
            release_at=datetime(2026, 7, 6, 11, 30, tzinfo=SYDNEY),
        )
        with self.assertRaisesRegex(CollectionFetchError, "conflicting same-day"):
            JobAdsAdapter(client=http).collect([event])

    def test_anz_missing_wrong_month_and_changed_markup_fail(self) -> None:
        event = self.anz_event()
        with self.subTest("delayed"):
            http = private_pages()
            http.set(
                ANZ_YEAR,
                fixture("anz/archive-2026.html").replace(b"2026-12-07 00:00", b"2026-11-30 00:00"),
            )
            with self.assertRaisesRegex(CollectionFetchError, "has no Job Ads article"):
                JobAdsAdapter(client=http).collect([event])
            self.assertEqual(http.calls, [ANZ_ARCHIVE, ANZ_YEAR])
        for label, body, error in (
            (
                "wrong month",
                fixture("anz/december.html").replace(b"November", b"October"),
                "expected one unambiguous",
            ),
            (
                "changed title markup",
                fixture("anz/december.html").replace(
                    b'class="article-hub__banner-title"', b'class="title"'
                ),
                "no unambiguous title",
            ),
            (
                "conflicting actuals",
                fixture("anz/december.html").replace(
                    b"</body>",
                    b"<p>ANZ-Indeed Australian Job Ads fell 9.9% m/m in November.</p></body>",
                ),
                "expected one unambiguous",
            ),
        ):
            with self.subTest(label):
                http = private_pages()
                http.set(ANZ_DECEMBER, body)
                with self.assertRaisesRegex(CollectionFetchError, error):
                    JobAdsAdapter(client=http).collect([event])

    def test_anz_malformed_revised_previous_is_not_treated_as_absent(self) -> None:
        http = private_pages()
        http.set(
            ANZ_OCTOBER,
            fixture("anz/october.html").replace(b"2.6% m/m", b"unknown% m/m"),
        )
        event = self.anz_event(
            period=date(2026, 9, 1),
            release_at=datetime(2026, 10, 6, 11, 30, tzinfo=SYDNEY),
        )
        with self.assertRaisesRegex(CollectionFetchError, "revised previous-month wording"):
            JobAdsAdapter(client=http).collect([event])

    def test_anz_parses_following_plain_prior_movement_and_ignores_trend_clause(self) -> None:
        cases = (
            (
                "ANZ-Indeed Australian Job Ads fell 3.2 per cent month on month in November "
                "following a downwardly revised 2.5 per cent month on month decline in October.",
                Decimal("-2.5"),
                "revised",
            ),
            (
                "ANZ-Indeed Australian Job Ads fell by 3.2 percent month on month in November "
                "following a strong 2.5 per cent month on month increase in October.",
                Decimal("2.5"),
                "prior-month movement",
            ),
            (
                "ANZ-Indeed Australian Job Ads fell 3.2% m/m in November following a downwardly "
                "revised 2.5% m/m decline in October. The trend series fell 0.4% m/m, after a "
                "1.3% m/m fall in October.",
                Decimal("-2.5"),
                "revised",
            ),
        )
        original = b"ANZ-Indeed Australian Job Ads fell 3.2% m/m in November."
        event = self.anz_event()
        for sentence, expected_previous, evidence in cases:
            with self.subTest(sentence=sentence):
                http = private_pages()
                http.set(
                    ANZ_DECEMBER,
                    fixture("anz/december.html").replace(original, sentence.encode()),
                )
                result = JobAdsAdapter(client=http).collect([event]).results[0]
                self.assertEqual(result.actual, Decimal("-3.2"))
                self.assertEqual(result.previous, expected_previous)
                self.assertIn(evidence, result.evidence)
                self.assertNotEqual(result.previous, Decimal("-1.3"))

    def test_ai_group_reads_both_negative_levels_without_deriving_previous(self) -> None:
        http = private_pages()
        source = AustralianIndustryIndexAdapter(client=http).collect(self.ai_group_events())
        by_name = {result.indicator.name: result for result in source.results}

        self.assertEqual(by_name[INDUSTRY_INDEX].actual, Decimal("-25.5"))
        self.assertEqual(by_name[CONSTRUCTION_INDEX].actual, Decimal("-18.8"))
        self.assertTrue(all(result.previous is None for result in source.results))
        self.assertNotEqual(by_name[INDUSTRY_INDEX].actual, Decimal("-4.6"))
        self.assertNotEqual(by_name[CONSTRUCTION_INDEX].actual, Decimal("6.9"))
        self.assertEqual(source.source_url, AI_GROUP_INDEX)
        self.assertEqual(http.calls, [AI_GROUP_INDEX])

    def test_ai_group_single_indicator_filter_ignores_an_invalid_unrequested_row(self) -> None:
        events = self.ai_group_events()
        cases = (
            (events[0], b"-18.8", Decimal("-25.5")),
            (events[1], b"-25.5", Decimal("-18.8")),
        )
        for requested, invalid_unrequested, expected in cases:
            with self.subTest(requested=requested.indicator.name):
                http = private_pages()
                http.set(
                    AI_GROUP_INDEX,
                    fixture("ai_group/november.html").replace(invalid_unrequested, b"unavailable"),
                )
                source = AustralianIndustryIndexAdapter(client=http).collect([requested])
                self.assertEqual(len(source.results), 1)
                self.assertEqual(source.results[0].indicator.name, requested.indicator.name)
                self.assertEqual(source.results[0].actual, expected)

    def test_ai_group_rejects_wrong_month_basis_and_changed_rows(self) -> None:
        events = self.ai_group_events()
        for label, original, replacement, error in (
            ("wrong month", b"November 2026", b"October 2026", "page title"),
            (
                "wrong basis",
                b"seasonally adjusted",
                b"original",
                "does not state a seasonally adjusted basis",
            ),
            ("changed construction", b"-18.8", b"unavailable", "expected one Australian PCI"),
        ):
            with self.subTest(label):
                http = private_pages()
                http.set(
                    AI_GROUP_INDEX,
                    fixture("ai_group/november.html").replace(original, replacement),
                )
                with self.assertRaisesRegex(CollectionFetchError, error):
                    AustralianIndustryIndexAdapter(client=http).collect(events)

    def test_ai_group_single_construction_rejects_page_without_seasonal_basis(self) -> None:
        http = private_pages()
        http.set(
            AI_GROUP_INDEX,
            fixture("ai_group/november.html").replace(b"seasonally adjusted", b"original"),
        )
        construction = self.ai_group_events()[1]
        with self.assertRaisesRegex(CollectionFetchError, "does not state a seasonally adjusted"):
            AustralianIndustryIndexAdapter(client=http).collect([construction])

    def test_ai_group_basis_check_ignores_hidden_and_script_text(self) -> None:
        http = private_pages()
        hidden = (
            b'<div style="display:none">Release data is on a seasonally adjusted basis.</div>'
            b'<script>var x = "on a seasonally adjusted basis";</script>'
            b"</body>"
        )
        body = (
            fixture("ai_group/november.html")
            .replace(b"seasonally adjusted", b"original")
            .replace(b"</body>", hidden)
        )
        http.set(AI_GROUP_INDEX, body)
        construction = self.ai_group_events()[1]
        with self.assertRaisesRegex(CollectionFetchError, "does not state a seasonally adjusted"):
            AustralianIndustryIndexAdapter(client=http).collect([construction])

    def test_ai_group_accepts_alternate_release_sentence_forms(self) -> None:
        http = private_pages()
        body = (
            fixture("ai_group/november.html")
            .replace(
                b"The Australian Industry Index\xc2\xae fell 4.6 points in November to end "
                b"the year at -25.5 on a seasonally adjusted basis.",
                b"The Australian Industry Index\xc2\xae rose modestly by 2.1 points in November "
                b"to -23.4 on a seasonally adjusted basis.",
            )
            .replace(
                b"The Australian PCI\xc2\xae (Construction) lifted by 6.9 points to -18.8 in "
                b"November but was still in contraction.",
                b"The Australian PCI\xc2\xae (Construction) recovered modestly by 2.2 points "
                b"in November to -16.6.",
            )
        )
        http.set(AI_GROUP_INDEX, body)
        source = AustralianIndustryIndexAdapter(client=http).collect(self.ai_group_events())
        by_name = {result.indicator.name: result for result in source.results}
        self.assertEqual(by_name[INDUSTRY_INDEX].actual, Decimal("-23.4"))
        self.assertEqual(by_name[CONSTRUCTION_INDEX].actual, Decimal("-16.6"))

    def test_exact_registration_and_leading_index_exclusion(self) -> None:
        registry = self.registry(private_pages())
        events = [self.westpac_event(), self.anz_event(), *self.ai_group_events()]
        expected_sources = {
            SENTIMENT_INDEX: Indicator.Source.WESTPAC_MI,
            JOB_ADS_MOM: Indicator.Source.ANZ,
            INDUSTRY_INDEX: Indicator.Source.AI_GROUP,
            CONSTRUCTION_INDEX: Indicator.Source.AI_GROUP,
        }
        for event in events:
            registration = registry.for_event(event)
            self.assertIsNotNone(registration)
            self.assertEqual(registration.source, expected_sources[event.indicator.name])
        leading = self.event(
            self.leading,
            date(2026, 11, 1),
            datetime(2026, 12, 16, 10, 30, tzinfo=SYDNEY),
        )
        self.assertIsNone(registry.for_event(leading))

    def test_adapter_request_validation_happens_before_network(self) -> None:
        http = private_pages()
        with self.assertRaisesRegex(CollectionFetchError, "no events"):
            ConsumerSentimentAdapter(client=http).collect([])
        event = self.anz_event()
        with self.assertRaisesRegex(CollectionFetchError, "duplicate requested result"):
            JobAdsAdapter(client=http).collect([event, event])
        ai_events = self.ai_group_events()
        ai_events[1].reference_period = date(2026, 10, 1)
        with self.assertRaisesRegex(CollectionFetchError, "mixed reference periods"):
            AustralianIndustryIndexAdapter(client=http).collect(ai_events)
        self.assertFalse(http.calls)

    def test_collector_revision_idempotence_consensus_and_blank_previous(self) -> None:
        http = private_pages()
        westpac = self.westpac_event(consensus=Decimal("80.0"), notes="keep westpac")
        anz = self.anz_event(previous=Decimal("2.6"), consensus=Decimal("-3.0"), notes="keep anz")
        industry, construction = self.ai_group_events(consensus=Decimal("-20.0"))
        industry.previous = Decimal("-19.1")
        industry.notes = "keep industry"
        industry.save(update_fields=["previous", "notes", "updated_at"])
        construction.previous = Decimal("-26.9")
        construction.save(update_fields=["previous", "updated_at"])
        events = [westpac, anz, industry, construction]
        original_schedules = {event.pk: event.release_at for event in events}
        collector = Collector(self.registry(http))

        report = collector.run(now=NOW)
        self.assertEqual((report.succeeded_count, report.event_count), (3, 4))
        expected = {
            westpac.pk: (Decimal("83.5"), Decimal("78.2")),
            anz.pk: (Decimal("-3.2"), Decimal("2.6")),
            industry.pk: (Decimal("-25.5"), Decimal("-19.1")),
            construction.pk: (Decimal("-18.8"), Decimal("-26.9")),
        }
        for event in events:
            event.refresh_from_db()
            self.assertEqual((event.actual, event.previous), expected[event.pk])
            self.assertIsNotNone(event.consensus)
            self.assertEqual(event.release_at, original_schedules[event.pk])
        self.assertEqual(
            (westpac.notes, anz.notes, industry.notes),
            ("keep westpac", "keep anz", "keep industry"),
        )
        self.assertEqual(FetchAttempt.objects.count(), 4)

        call_count = len(http.calls)
        self.assertEqual(collector.run(now=NOW).event_count, 0)
        self.assertEqual(len(http.calls), call_count)
        self.assertEqual(Event.objects.count(), 4)
        self.assertEqual(FetchAttempt.objects.count(), 4)

        http.set(WESTPAC_ARTICLE, fixture("westpac/december.html").replace(b"83.5", b"83.6"))
        http.set(ANZ_DECEMBER, fixture("anz/december.html").replace(b"3.2%", b"3.3%"))
        http.set(AI_GROUP_INDEX, fixture("ai_group/november.html").replace(b"-25.5", b"-25.6"))
        revised = collector.run(now=NOW + timedelta(days=1), reconcile=True)
        self.assertEqual(revised.updated_count, 3)
        for event, old, new in (
            (westpac, Decimal("83.5"), Decimal("83.6")),
            (anz, Decimal("-3.2"), Decimal("-3.3")),
            (industry, Decimal("-25.5"), Decimal("-25.6")),
        ):
            event.refresh_from_db()
            self.assertEqual(event.actual, new)
            revision = event.revisions.filter(field="actual").first()
            self.assertEqual((revision.old_value, revision.new_value), (old, new))
        self.assertEqual(ResultRevision.objects.filter(field="consensus").count(), 0)

    def test_ai_group_changed_row_rolls_back_both_existing_values(self) -> None:
        http = private_pages()
        http.set(
            AI_GROUP_INDEX,
            fixture("ai_group/november.html").replace(b"-18.8", b"unavailable"),
        )
        events = self.ai_group_events(
            actual=Decimal("-20.0"), previous=Decimal("-19.0"), consensus=Decimal("-21.0")
        )
        report = Collector(self.registry(http)).run(now=NOW)

        self.assertEqual((report.failed_count, report.event_count), (1, 2))
        for event in events:
            event.refresh_from_db()
            self.assertEqual(event.actual, Decimal("-20.0"))
            self.assertEqual(event.previous, Decimal("-19.0"))
            self.assertEqual(event.consensus, Decimal("-21.0"))
        self.assertEqual(FetchAttempt.objects.filter(outcome="succeeded").count(), 0)
