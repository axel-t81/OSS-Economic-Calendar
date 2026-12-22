"""Tests: site smoke tests, models, management commands, admin, and calendar views."""

import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail, management
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from . import services
from .collector import (
    AdapterRegistry,
    CollectionFetchError,
    Collector,
    CollectorLock,
    RunnerLock,
    SourceResult,
    reconciliation_due,
)
from .http import HttpClient, HttpError, HttpPolicy, ResponseTooLarge
from .models import (
    CollectionState,
    CollectorState,
    Event,
    FetchAttempt,
    Indicator,
    ResultRevision,
)
from .services import (
    CollectionError,
    FieldChange,
    PublisherResult,
    describe_changes,
    parse_decimal,
    record_failure,
    record_results,
    upsert_event,
)
from .templatetags.event_tags import fmt_value

SYDNEY = ZoneInfo("Australia/Sydney")


def sydney_datetime(year: int, month: int, day: int, hour: int, minute: int = 0):
    """Sydney-aware datetime — lets tests pin exact wall-clock times."""
    return datetime(year, month, day, hour, minute, tzinfo=SYDNEY)


class HomeViewTests(TestCase):
    def test_home_page_returns_200(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)

    def test_home_page_renders_site_name(self) -> None:
        response = self.client.get("/")
        self.assertContains(response, "OSS Economic Calendar")

    def test_ga4_tag_rendered_when_configured(self) -> None:
        with self.settings(GA4_MEASUREMENT_ID="G-TEST123"):
            response = self.client.get("/")
        self.assertContains(response, "googletagmanager.com/gtag/js?id=G-TEST123")
        self.assertContains(response, "gtag('config', 'G-TEST123')")

    def test_ga4_tag_omitted_when_not_configured(self) -> None:
        with self.settings(GA4_MEASUREMENT_ID=""):
            response = self.client.get("/")
        self.assertNotContains(response, "googletagmanager.com/gtag/js")

    def test_admin_login_reachable(self) -> None:
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)


class EmailConfigurationTests(TestCase):
    def test_smtp_connection_has_a_finite_timeout_without_opening_a_socket(self) -> None:
        connection = mail.get_connection(backend="django.core.mail.backends.smtp.EmailBackend")
        self.assertEqual(connection.timeout, settings.EMAIL_TIMEOUT)
        self.assertGreater(connection.timeout, 0)


class IndicatorTests(TestCase):
    def test_slug_generated_and_stable(self) -> None:
        indicator = Indicator.objects.create(
            name="Consumer Price Index (YoY)",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.YOY,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Monthly Consumer Price Index Indicator",
        )
        self.assertEqual(indicator.slug, "consumer-price-index-yoy")
        indicator.name = "Renamed Later"
        indicator.save()
        indicator.refresh_from_db()
        self.assertEqual(indicator.slug, "consumer-price-index-yoy")

    def test_duplicate_names_rejected(self) -> None:
        fields = {
            "frequency": Indicator.Frequency.MONTHLY,
            "measure": Indicator.Measure.LEVEL,
            "unit": "%",
            "source": Indicator.Source.ABS,
            "source_release": "Test Release",
        }
        Indicator.objects.create(name="Unemployment Rate", **fields)
        with self.assertRaises(IntegrityError):
            Indicator.objects.create(name="Unemployment Rate", **fields)


class EventTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.monthly = Indicator.objects.create(
            name="Unemployment Rate",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Labour Force, Australia",
        )
        cls.quarterly = Indicator.objects.create(
            name="Gross Domestic Product (QoQ)",
            frequency=Indicator.Frequency.QUARTERLY,
            measure=Indicator.Measure.QOQ,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Australian National Accounts",
        )

    def test_unique_indicator_reference_period(self) -> None:
        Event.objects.create(
            indicator=self.monthly, reference_period="2026-10-01", release_at=timezone.now()
        )
        with self.assertRaises(IntegrityError):
            Event.objects.create(
                indicator=self.monthly, reference_period="2026-10-01", release_at=timezone.now()
            )

    def test_reference_period_label_monthly(self) -> None:
        event = Event.objects.create(
            indicator=self.monthly, reference_period=date(2026, 10, 1), release_at=timezone.now()
        )
        self.assertEqual(event.reference_period_label, "OCT 2026")

    def test_reference_period_label_quarterly(self) -> None:
        event = Event.objects.create(
            indicator=self.quarterly, reference_period=date(2026, 7, 1), release_at=timezone.now()
        )
        self.assertEqual(event.reference_period_label, "Q3 2026")

    def test_is_past(self) -> None:
        past = Event.objects.create(
            indicator=self.monthly,
            reference_period="2026-10-01",
            release_at=timezone.now() - timedelta(hours=1),
        )
        future = Event.objects.create(
            indicator=self.monthly,
            reference_period="2026-11-01",
            release_at=timezone.now() + timedelta(days=7),
        )
        self.assertTrue(past.is_past)
        self.assertFalse(future.is_past)

    def test_surprise(self) -> None:
        event = Event.objects.create(
            indicator=self.monthly,
            reference_period="2026-10-01",
            release_at=timezone.now(),
            actual=Decimal("4.200"),
            consensus=Decimal("4.000"),
        )
        self.assertEqual(event.surprise, Decimal("0.200"))

    def test_surprise_none_without_both_values(self) -> None:
        no_actual = Event.objects.create(
            indicator=self.monthly,
            reference_period="2026-10-01",
            release_at=timezone.now(),
            consensus=Decimal("4.000"),
        )
        self.assertIsNone(no_actual.surprise)


class SeedIndicatorsCommandTests(TestCase):
    def test_seed_is_idempotent_and_loads_catalogue(self) -> None:
        management.call_command("seed_indicators")
        self.assertEqual(Indicator.objects.count(), 57)
        self.assertEqual(Indicator.objects.filter(is_active=True).count(), 57)
        management.call_command("seed_indicators")
        self.assertEqual(Indicator.objects.count(), 57)

    def test_seed_source_faithful_names(self) -> None:
        management.call_command("seed_indicators")
        cpi = Indicator.objects.get(name="Consumer Price Index (YoY)")
        self.assertEqual(cpi.source, Indicator.Source.ABS)
        self.assertEqual(cpi.standard_name, "CPI (YoY)")
        self.assertEqual(cpi.source_release, "Consumer Price Index, Australia")
        self.assertTrue(Indicator.objects.filter(name="Balance on Goods").exists())
        self.assertTrue(Indicator.objects.filter(name="Cotality Home Value Index (MoM)").exists())

    def test_core_releases_are_in_the_catalogue(self) -> None:
        management.call_command("seed_indicators")
        cash_rate = Indicator.objects.get(name="Cash Rate Target")
        self.assertEqual(cash_rate.frequency, Indicator.Frequency.IRREGULAR)
        self.assertEqual(cash_rate.source, Indicator.Source.RBA)
        job_ads = Indicator.objects.get(name="ANZ-Indeed Australian Job Ads (MoM)")
        self.assertEqual(job_ads.source, Indicator.Source.ANZ)
        nab = Indicator.objects.get(name="NAB Business Conditions")
        self.assertEqual(nab.source, Indicator.Source.NAB)
        home_loans = Indicator.objects.get(name="New Owner-Occupier Loan Commitments (QoQ)")
        self.assertEqual(home_loans.frequency, Indicator.Frequency.QUARTERLY)
        quarterly_cpi = Indicator.objects.get(name="Consumer Price Index (QoQ)")
        self.assertEqual(quarterly_cpi.frequency, Indicator.Frequency.QUARTERLY)

    def test_retired_indicators_are_deactivated_not_deleted(self) -> None:
        # A row that predates the retirement is switched off, not removed.
        retired = Indicator.objects.create(
            name="Weighted Median CPI (YoY)",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.YOY,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Consumer Price Index, Australia",
        )
        management.call_command("seed_indicators")
        retired.refresh_from_db()
        self.assertFalse(retired.is_active)
        self.assertEqual(Indicator.objects.count(), 58)
        self.assertEqual(Indicator.objects.filter(is_active=True).count(), 57)

    def test_renamed_indicators_keep_their_row_and_events(self) -> None:
        old = Indicator.objects.create(
            name="Balance on Goods and Services",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="AUD m",
            source=Indicator.Source.ABS,
            source_release="International Trade: Goods and Services",
        )
        Event.objects.create(
            indicator=old,
            reference_period=date(2026, 9, 1),
            release_at=sydney_datetime(2026, 11, 5, 11, 30),
        )
        slug = old.slug
        management.call_command("seed_indicators")
        old.refresh_from_db()
        self.assertEqual(old.name, "Balance on Goods")
        self.assertEqual(old.slug, slug)
        self.assertEqual(old.source_release, "International Trade in Goods")
        self.assertEqual(old.events.count(), 1)
        self.assertEqual(Indicator.objects.count(), 57)

    def test_westpac_leading_rename_preserves_identity_and_corrects_measure(self) -> None:
        old = Indicator.objects.create(
            name="Westpac-Melbourne Institute Leading Index of Economic Activity (MoM)",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.MOM,
            unit="%",
            source=Indicator.Source.WESTPAC_MI,
            source_release="Westpac-Melbourne Institute Leading Index of Economic Activity",
        )
        event = Event.objects.create(
            indicator=old,
            reference_period=date(2026, 11, 1),
            release_at=sydney_datetime(2026, 12, 16, 10, 30),
        )
        indicator_pk, slug, event_pk = old.pk, old.slug, event.pk

        management.call_command("seed_indicators")

        old.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual(old.pk, indicator_pk)
        self.assertEqual(old.slug, slug)
        self.assertEqual(
            old.name,
            "Westpac-Melbourne Institute Leading Index of Economic Activity (6-month annualised)",
        )
        self.assertEqual(old.measure, Indicator.Measure.SIX_MONTH_ANNUALISED)
        self.assertEqual(old.standard_name, "Leading Economic Index (6-month annualised)")
        self.assertEqual(event.pk, event_pk)
        self.assertEqual(event.indicator_id, indicator_pk)

    def test_reseed_does_not_reactivate_retired(self) -> None:
        management.call_command("seed_indicators")
        indicator = Indicator.objects.get(name="Unemployment Rate")
        indicator.is_active = False
        indicator.save()
        management.call_command("seed_indicators")
        indicator.refresh_from_db()
        self.assertFalse(indicator.is_active)


IMPORT_HEADER = "indicator,reference_period,release_at,actual,previous,consensus,source_url,notes\n"


def csv_row(
    indicator: str,
    reference_period: str,
    release_at: str,
    actual: str = "",
    previous: str = "",
    consensus: str = "",
    source_url: str = "",
    notes: str = "",
) -> str:
    """One import_events data line in the canonical column order."""
    return (
        f"{indicator},{reference_period},{release_at},"
        f"{actual},{previous},{consensus},{source_url},{notes}\n"
    )


class ImportEventsCommandTests(TestCase):
    """`import_events`: CSV upsert keyed on (indicator, reference_period)."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.monthly = Indicator.objects.create(
            name="Unemployment Rate",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Labour Force, Australia",
        )
        cls.quarterly = Indicator.objects.create(
            name="Gross Domestic Product (QoQ)",
            frequency=Indicator.Frequency.QUARTERLY,
            measure=Indicator.Measure.QOQ,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Australian National Accounts",
        )

    def run_import(self, *files: str, **options: object) -> str:
        """Write each CSV body to its own temp file and import them all."""
        out = StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for number, body in enumerate(files, start=1):
                path = Path(tmp) / f"batch-{number}.csv"
                path.write_text(body, encoding="utf-8")
                paths.append(path)
            management.call_command("import_events", *paths, stdout=out, **options)
        return out.getvalue()

    def assert_rejected(self, *files: str) -> str:
        """The load must fail, list every problem, and write nothing."""
        with self.assertRaises(CommandError) as caught:
            self.run_import(*files)
        self.assertEqual(Event.objects.count(), 0)
        return str(caught.exception)

    def test_creates_events_in_sydney_time(self) -> None:
        out = self.run_import(
            IMPORT_HEADER
            + csv_row(
                "Unemployment Rate",
                "2026-10-01",
                "2026-11-19 11:30",
                previous="4.7",
                consensus="4.5",
                source_url="https://example.org/lf",
            )
        )
        event = Event.objects.get(indicator=self.monthly, reference_period=date(2026, 10, 1))
        self.assertEqual(event.release_at, sydney_datetime(2026, 11, 19, 11, 30))
        self.assertIsNone(event.actual)
        self.assertEqual(event.previous, Decimal("4.7"))
        self.assertEqual(event.consensus, Decimal("4.5"))
        self.assertEqual(event.source_url, "https://example.org/lf")
        self.assertIn("1 created, 0 updated, 0 unchanged", out)

    def test_release_times_follow_sydney_daylight_saving(self) -> None:
        self.run_import(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-06-01", "2026-07-16 11:30")
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        )
        july = Event.objects.get(reference_period=date(2026, 6, 1)).release_at
        november = Event.objects.get(reference_period=date(2026, 10, 1)).release_at
        # 11:30 in Sydney is 01:30 UTC under AEST and 00:30 UTC under AEDT.
        self.assertEqual(july.astimezone(UTC).strftime("%H:%M"), "01:30")
        self.assertEqual(november.astimezone(UTC).strftime("%H:%M"), "00:30")

    def test_rerunning_a_batch_changes_nothing(self) -> None:
        batch = (
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", previous="4.7")
            + csv_row("Gross Domestic Product (QoQ)", "2026-07-01", "2026-12-02 11:30")
        )
        self.run_import(batch)
        out = self.run_import(batch)
        self.assertEqual(Event.objects.count(), 2)
        self.assertIn("0 created, 0 updated, 2 unchanged", out)

    def test_rerun_fills_in_values_and_leaves_the_rest(self) -> None:
        before = csv_row(
            "Unemployment Rate", "2026-10-01", "2026-11-19 11:30", previous="4.7", consensus="4.7"
        )
        after = csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", "4.9", "4.7", "4.7")
        self.run_import(IMPORT_HEADER + before)
        out = self.run_import(IMPORT_HEADER + after)
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(event.actual, Decimal("4.9"))
        self.assertEqual(event.previous, Decimal("4.7"))
        self.assertEqual(Event.objects.count(), 1)
        self.assertIn("1 updated", out)
        self.assertIn("actual: — → 4.9", out)

    def test_blank_cells_never_clear_stored_values(self) -> None:
        full = csv_row(
            "Unemployment Rate",
            "2026-10-01",
            "2026-11-19 11:30",
            "4.9",
            "4.7",
            "4.7",
            "https://example.org/lf",
            "revised",
        )
        self.run_import(IMPORT_HEADER + full)
        self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        )
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(
            (event.actual, event.previous, event.consensus),
            (Decimal("4.9"), Decimal("4.7"), Decimal("4.7")),
        )
        self.assertEqual(event.source_url, "https://example.org/lf")
        self.assertEqual(event.notes, "revised")

    def test_rescheduled_release_time_is_applied(self) -> None:
        self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        )
        self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-20 11:30")
        )
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(event.release_at, sydney_datetime(2026, 11, 20, 11, 30))
        self.assertEqual(Event.objects.count(), 1)

    def test_imported_update_refreshes_updated_at(self) -> None:
        self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        )
        # .update() bypasses auto_now: the row now looks last touched yesterday.
        stale = timezone.now() - timedelta(days=1)
        Event.objects.filter(reference_period=date(2026, 10, 1)).update(updated_at=stale)
        self.run_import(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", actual="4.9")
        )
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(event.actual, Decimal("4.9"))
        self.assertGreater(event.updated_at, stale)

    def test_loads_several_files_in_one_run(self) -> None:
        out = self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30"),
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-11-01", "2026-12-17 11:30"),
        )
        self.assertEqual(Event.objects.count(), 2)
        self.assertIn("2 created", out)

    def test_dry_run_reports_changes_without_writing(self) -> None:
        self.run_import(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        )
        out = self.run_import(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", actual="4.9")
            + csv_row("Unemployment Rate", "2026-11-01", "2026-12-17 11:30"),
            dry_run=True,
        )
        self.assertEqual(Event.objects.count(), 1)
        self.assertIsNone(Event.objects.get(reference_period=date(2026, 10, 1)).actual)
        self.assertIn("DRY RUN", out)
        self.assertIn("actual: — → 4.9", out)
        self.assertIn("1 created, 1 updated", out)

    def test_unknown_indicator_rejects_the_whole_load(self) -> None:
        message = self.assert_rejected(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
            + csv_row("Not An Indicator", "2026-10-01", "2026-11-19 11:30")
        )
        self.assertIn("Nothing was imported", message)
        self.assertIn("batch-1.csv:3: unknown indicator 'Not An Indicator'", message)

    def test_inactive_indicator_is_rejected(self) -> None:
        Indicator.objects.create(
            name="Retired Series",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Test Release",
            is_active=False,
        )
        message = self.assert_rejected(
            IMPORT_HEADER + csv_row("Retired Series", "2026-10-01", "2026-11-19 11:30")
        )
        self.assertIn("'Retired Series' is inactive", message)

    def test_every_bad_row_is_reported(self) -> None:
        message = self.assert_rejected(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-15", "2026-11-19 11:30")
            + csv_row("Unemployment Rate", "2026-11-01", "19/11/2026")
            + csv_row("Unemployment Rate", "2026-12-01", "2026-12-17 11:30", actual="4.9%")
        )
        self.assertIn("batch-1.csv:2: reference_period must be the first day", message)
        self.assertIn("batch-1.csv:3: release_at must be", message)
        self.assertIn("batch-1.csv:4: actual must be a number", message)

    def test_non_finite_numbers_are_rejected(self) -> None:
        # Decimal() happily parses these, so they need ruling out explicitly.
        message = self.assert_rejected(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", actual="NaN")
            + csv_row("Unemployment Rate", "2026-11-01", "2026-12-17 11:30", previous="Infinity")
        )
        self.assertIn("batch-1.csv:2: actual must be a finite number", message)
        self.assertIn("batch-1.csv:3: previous must be a finite number", message)

    def test_numbers_too_large_for_the_field_are_rejected(self) -> None:
        message = self.assert_rejected(
            IMPORT_HEADER
            + csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30", actual="1000000000")
        )
        self.assertIn("batch-1.csv:2: actual must fit the field", message)

    def test_extra_decimal_places_are_fitted_and_the_rerun_is_unchanged(self) -> None:
        body = IMPORT_HEADER + csv_row(
            "Unemployment Rate", "2026-10-01", "2026-11-19 11:30", actual="4.9126"
        )
        self.run_import(body)
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(event.actual, Decimal("4.913"))
        out = self.run_import(body)
        self.assertIn("0 created, 0 updated, 1 unchanged", out)

    def test_quarterly_reference_period_must_start_a_quarter(self) -> None:
        message = self.assert_rejected(
            IMPORT_HEADER
            + csv_row("Gross Domestic Product (QoQ)", "2026-08-01", "2026-12-02 11:30")
        )
        self.assertIn("must start a quarter", message)

    def test_release_cannot_precede_its_reference_period(self) -> None:
        message = self.assert_rejected(
            IMPORT_HEADER + csv_row("Unemployment Rate", "2026-10-01", "2026-09-30 11:30")
        )
        self.assertIn("release_at is before its reference period", message)

    def test_duplicate_key_within_a_file_is_rejected(self) -> None:
        row = csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        message = self.assert_rejected(IMPORT_HEADER + row + row)
        self.assertRegex(message, r"batch-1\.csv:3: duplicate of .*?batch-1\.csv:2 ")

    def test_duplicate_key_across_files_names_both_files(self) -> None:
        row = csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        other = csv_row("Gross Domestic Product (QoQ)", "2026-07-01", "2026-12-02 11:30")
        message = self.assert_rejected(IMPORT_HEADER + row, IMPORT_HEADER + other + row)
        self.assertRegex(message, r"batch-2\.csv:3: duplicate of .*?batch-1\.csv:2 ")

    def test_header_must_match_the_expected_columns(self) -> None:
        message = self.assert_rejected("indicator,reference_period,release_at,conensus\n")
        self.assertIn("unexpected column(s): conensus", message)
        message = self.assert_rejected("indicator,reference_period\n")
        self.assertIn("missing column(s): release_at", message)

    def test_padded_header_names_still_load_values(self) -> None:
        # Spreadsheet exports sometimes pad header names with spaces.
        header = (
            "indicator ,reference_period ,release_at ,actual ,"
            "previous ,consensus ,source_url ,notes \n"
        )
        self.run_import(
            header
            + csv_row(
                "Unemployment Rate",
                "2026-10-01",
                "2026-11-19 11:30",
                "4.9",
                "4.7",
                "4.5",
                "https://example.org/lf",
                "padded header",
            )
        )
        event = Event.objects.get(reference_period=date(2026, 10, 1))
        self.assertEqual(
            (event.actual, event.previous, event.consensus),
            (Decimal("4.9"), Decimal("4.7"), Decimal("4.5")),
        )
        self.assertEqual(event.source_url, "https://example.org/lf")
        self.assertEqual(event.notes, "padded header")

    def test_extra_cells_are_rejected(self) -> None:
        row = csv_row("Unemployment Rate", "2026-10-01", "2026-11-19 11:30")
        message = self.assert_rejected(IMPORT_HEADER + row.rstrip("\n") + ",stray\n")
        self.assertIn("batch-1.csv:2: more cells than columns", message)

    def test_missing_file_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CommandError) as caught:
                management.call_command("import_events", Path(tmp) / "nope.csv", stdout=StringIO())
        self.assertIn("nope.csv", str(caught.exception))


# --- Result collection: the shared write path and its audit models (CAL-18) ----

RELEASE_URL = "https://www.abs.gov.au/statistics/labour/labour-force-australia/oct-2026"
PARSER = "abs_labour_force_html/1"
OCTOBER = date(2026, 10, 1)
# 11:32 in Sydney on the morning after the clocks changed: two minutes after release.
NOW = datetime(2026, 11, 19, 0, 32, tzinfo=UTC)
RETRIEVED = sydney_datetime(2026, 11, 19, 11, 31)


def make_indicator(name: str, **overrides) -> Indicator:
    values = {
        "frequency": Indicator.Frequency.MONTHLY,
        "measure": Indicator.Measure.LEVEL,
        "unit": "%",
        "source": Indicator.Source.ABS,
        "source_release": "Test Release",
        **overrides,
    }
    return Indicator.objects.create(name=name, **values)


def collect(results, **options) -> services.CollectionReport:
    """record_results with the standard release evidence."""
    return record_results(
        results,
        source_url=RELEASE_URL,
        retrieved_at=RETRIEVED,
        parser_version=PARSER,
        **options,
    )


def clock() -> mock._patch:
    """Freeze the services' clock at NOW."""
    return mock.patch("events.services.timezone.now", return_value=NOW)


class CollectionTestCase(TestCase):
    """Two indicators from one publisher release (Labour Force), not yet collected."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.unemployment = make_indicator("Unemployment Rate")
        cls.participation = make_indicator("Participation Rate")

    @staticmethod
    def schedule(indicator: Indicator, reference_period: date = OCTOBER, **values) -> Event:
        """A scheduled event with its forecast entered, as the CSV batches create them."""
        return Event.objects.create(
            indicator=indicator,
            reference_period=reference_period,
            release_at=sydney_datetime(2026, 11, 19, 11, 30),
            **values,
        )

    def collect_one(self) -> FetchAttempt:
        """Record the unemployment rate from the release; returns its attempt."""
        collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
        return FetchAttempt.objects.get()

    def labour_force(self) -> list[PublisherResult]:
        """The October Labour Force release: both indicators, one page."""
        return [
            PublisherResult(
                self.unemployment,
                OCTOBER,
                actual=Decimal("4.9"),
                previous=Decimal("4.7"),
                evidence="table 1, row 'Unemployment rate'",
            ),
            PublisherResult(
                "Participation Rate",
                OCTOBER,
                actual=Decimal("64.5"),
                previous=Decimal("64.2"),
                evidence="table 1, row 'Participation rate'",
            ),
        ]


class ParseDecimalTests(TestCase):
    """The finite, field-fitted number rule the CSV importer and collector share."""

    def test_blank_means_not_supplied(self) -> None:
        self.assertEqual(parse_decimal("actual", ""), (None, None))
        self.assertEqual(parse_decimal("actual", None), (None, None))

    def test_numbers_are_read_at_face_value(self) -> None:
        self.assertEqual(parse_decimal("actual", "4.9"), (Decimal("4.9"), None))
        self.assertEqual(parse_decimal("actual", 4.9), (Decimal("4.9"), None))
        self.assertEqual(parse_decimal("actual", 0), (Decimal("0"), None))

    def test_non_numbers_are_refused(self) -> None:
        self.assertEqual(parse_decimal("actual", "4.9%"), (None, "actual must be a number"))

    def test_non_finite_values_are_refused(self) -> None:
        for value in ("NaN", "Infinity", "-inf", Decimal("sNaN")):
            with self.subTest(value=value):
                self.assertEqual(
                    parse_decimal("actual", value), (None, "actual must be a finite number")
                )

    def test_extra_decimal_places_are_rounded_like_the_field_stores_them(self) -> None:
        # Django's DecimalField quantizes with ROUND_HALF_EVEN, so fitting here
        # means a re-read of the same page compares equal to the stored value.
        for raw, expected in (
            ("4.9124", Decimal("4.912")),
            ("4.9125", Decimal("4.912")),
            ("4.9126", Decimal("4.913")),
            ("-4.9125", Decimal("-4.912")),
            ("0.0004", Decimal("0.000")),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_decimal("actual", raw), (expected, None))

    def test_values_too_large_for_the_field_are_refused(self) -> None:
        message = "actual must fit the field (at most 12 digits, 3 decimal places)"
        for value in ("1000000000", "1234567890.123", "999999999.9995", "1E+50"):
            with self.subTest(value=value):
                self.assertEqual(parse_decimal("actual", value), (None, message))
        self.assertEqual(parse_decimal("actual", "999999999.999"), (Decimal("999999999.999"), None))
        self.assertEqual(
            parse_decimal("actual", "999999999.9994"), (Decimal("999999999.999"), None)
        )


class UpsertEventTests(CollectionTestCase):
    """upsert_event: the write path the importer and the collector share."""

    def test_create_sets_every_supplied_field(self) -> None:
        release_at = sydney_datetime(2026, 11, 19, 11, 30)
        change = upsert_event(
            self.unemployment,
            OCTOBER,
            {"release_at": release_at, "previous": Decimal("4.7"), "consensus": Decimal("4.5")},
        )
        self.assertTrue(change.created)
        self.assertEqual(change.outcome, "created")
        self.assertEqual(
            change.changes,
            (
                FieldChange("release_at", None, release_at),
                FieldChange("previous", None, Decimal("4.7")),
                FieldChange("consensus", None, Decimal("4.5")),
            ),
        )
        self.assertEqual(change.label, "Unemployment Rate · OCT 2026")
        event = Event.objects.get(indicator=self.unemployment, reference_period=OCTOBER)
        self.assertEqual(change.event, event)
        self.assertIsNone(event.actual)
        self.assertEqual((event.previous, event.consensus), (Decimal("4.7"), Decimal("4.5")))

    def test_update_reports_field_level_old_and_new(self) -> None:
        event = self.schedule(self.unemployment, consensus=Decimal("4.5"), previous=Decimal("4.7"))
        change = upsert_event(
            self.unemployment, OCTOBER, {"actual": Decimal("4.9"), "previous": Decimal("4.7")}
        )
        self.assertFalse(change.created)
        self.assertEqual(change.outcome, "updated")
        # previous was already 4.7, so it is not part of the change.
        self.assertEqual(change.changes, (FieldChange("actual", None, Decimal("4.9")),))
        self.assertEqual(describe_changes(change.changes), "actual: — → 4.9")
        event.refresh_from_db()
        self.assertEqual(event.actual, Decimal("4.9"))

    def test_unchanged_when_values_only_differ_in_representation(self) -> None:
        release_at = sydney_datetime(2026, 11, 19, 11, 30)
        event = self.schedule(self.unemployment)
        # What SQLite hands back: UTC, and three decimal places.
        Event.objects.filter(pk=event.pk).update(
            actual=Decimal("4.700"), release_at=release_at.astimezone(UTC)
        )
        change = upsert_event(
            self.unemployment, OCTOBER, {"release_at": release_at, "actual": Decimal("4.7")}
        )
        self.assertEqual(change.outcome, "unchanged")
        self.assertEqual(change.changes, ())

    def test_extra_decimal_places_are_fitted_before_the_diff(self) -> None:
        self.schedule(self.unemployment, actual=Decimal("4.913"))
        change = upsert_event(self.unemployment, OCTOBER, {"actual": Decimal("4.9126")})
        self.assertEqual(change.outcome, "unchanged")

    def test_unstorable_value_is_refused_before_touching_the_database(self) -> None:
        with self.assertRaisesMessage(ValueError, "actual must fit the field"):
            upsert_event(self.unemployment, OCTOBER, {"actual": Decimal("1000000000")})
        self.assertEqual(Event.objects.count(), 0)

    def test_unchanged_leaves_updated_at_alone(self) -> None:
        event = self.schedule(self.unemployment, actual=Decimal("4.9"))
        stale = timezone.now() - timedelta(days=1)
        Event.objects.filter(pk=event.pk).update(updated_at=stale)
        upsert_event(self.unemployment, OCTOBER, {"actual": Decimal("4.9")})
        self.assertEqual(Event.objects.get(pk=event.pk).updated_at, stale)

    def test_blank_values_never_clear_stored_values(self) -> None:
        event = self.schedule(
            self.unemployment,
            actual=Decimal("4.9"),
            previous=Decimal("4.7"),
            consensus=Decimal("4.5"),
        )
        change = upsert_event(
            self.unemployment,
            OCTOBER,
            {"actual": None, "previous": "", "consensus": Decimal("4.4")},
        )
        self.assertEqual(
            change.changes, (FieldChange("consensus", Decimal("4.5"), Decimal("4.4")),)
        )
        event.refresh_from_db()
        self.assertEqual((event.actual, event.previous), (Decimal("4.9"), Decimal("4.7")))

    def test_zero_is_a_value_not_a_blank(self) -> None:
        self.schedule(self.unemployment)
        upsert_event(self.unemployment, OCTOBER, {"actual": Decimal("0")})
        self.assertEqual(Event.objects.get().actual, Decimal("0"))

    def test_identity_and_bookkeeping_fields_are_not_writable(self) -> None:
        for field in ("indicator", "reference_period", "id", "created_at", "updated_at"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                upsert_event(self.unemployment, OCTOBER, {field: "x"})
        self.assertEqual(Event.objects.count(), 0)

    def test_dry_run_reports_an_update_without_writing(self) -> None:
        event = self.schedule(self.unemployment)
        preview = upsert_event(self.unemployment, OCTOBER, {"actual": Decimal("4.9")}, write=False)
        self.assertEqual(preview.outcome, "updated")
        self.assertEqual(preview.changes, (FieldChange("actual", None, Decimal("4.9")),))
        self.assertIsNone(Event.objects.get(pk=event.pk).actual)

    def test_dry_run_previews_a_create_without_writing(self) -> None:
        preview = upsert_event(
            self.unemployment, date(2026, 11, 1), {"actual": Decimal("4.9")}, write=False
        )
        self.assertEqual(preview.outcome, "created")
        self.assertIsNone(preview.event.pk)
        self.assertEqual(preview.event.actual, Decimal("4.9"))
        self.assertEqual(preview.label, "Unemployment Rate · NOV 2026")
        self.assertEqual(Event.objects.count(), 0)


class RecordResultsTests(CollectionTestCase):
    """record_results: one publisher release, written whole or not at all."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.unemployment_event = cls.schedule(cls.unemployment, consensus=Decimal("4.5"))
        cls.participation_event = cls.schedule(cls.participation, consensus=Decimal("64.2"))

    def assert_nothing_collected(self) -> None:
        """No value, attempt, revision or state that could pass for a success."""
        for event in (self.unemployment_event, self.participation_event):
            event.refresh_from_db()
            self.assertIsNone(event.actual)
            self.assertIsNone(event.previous)
            self.assertEqual(event.source_url, "")
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(ResultRevision.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)

    def test_writes_figures_and_source_but_nothing_else(self) -> None:
        before = Event.objects.get(pk=self.unemployment_event.pk)
        report = collect(
            [
                PublisherResult(
                    self.unemployment, OCTOBER, actual=Decimal("4.9"), previous=Decimal("4.7")
                )
            ]
        )
        after = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual(
            (after.actual, after.previous, after.source_url),
            (Decimal("4.9"), Decimal("4.7"), RELEASE_URL),
        )
        # The forecast, the schedule, the notes and the identity are exactly as they were.
        for field in ("consensus", "release_at", "reference_period", "indicator", "notes"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertGreater(after.updated_at, before.updated_at)
        (change,) = report.changes
        self.assertEqual(change.outcome, "updated")
        self.assertEqual(
            [changed.field for changed in change.changes], ["actual", "previous", "source_url"]
        )

    def test_one_release_updates_every_indicator(self) -> None:
        with clock():
            report = collect(self.labour_force())
        self.assertEqual([change.outcome for change in report.changes], ["updated", "updated"])
        self.assertEqual(
            [change.label for change in report.changes],
            ["Unemployment Rate · OCT 2026", "Participation Rate · OCT 2026"],
        )
        for event, actual in ((self.unemployment_event, "4.9"), (self.participation_event, "64.5")):
            event.refresh_from_db()  # the service saved its own copy of the row
            self.assertEqual(event.actual, Decimal(actual))
        self.assertEqual(len(report.attempts), 2)
        self.assertEqual(len({attempt.attempted_at for attempt in report.attempts}), 1)

    def test_every_value_change_is_a_revision_with_its_evidence(self) -> None:
        collect(
            [
                PublisherResult(
                    self.unemployment,
                    OCTOBER,
                    actual=Decimal("4.9"),
                    previous=Decimal("4.7"),
                    evidence="table 1",
                )
            ]
        )
        # The publisher later revises the previous period.
        collect(
            [
                PublisherResult(
                    self.unemployment, OCTOBER, actual=Decimal("4.9"), previous=Decimal("4.8")
                )
            ]
        )

        event = Event.objects.get(pk=self.unemployment_event.pk)
        # Newest first: the revision, then the first values recorded from blank.
        self.assertEqual(
            [(r.field, r.old_value, r.new_value) for r in event.revisions.all()],
            [
                ("previous", Decimal("4.7"), Decimal("4.8")),
                ("actual", None, Decimal("4.9")),
                ("previous", None, Decimal("4.7")),
            ],
        )
        for revision in event.revisions.all():
            with self.subTest(field=revision.field, old=revision.old_value):
                self.assertEqual(revision.event, event)
                self.assertEqual(revision.attempt.event, event)
                self.assertEqual(revision.attempt.outcome, FetchAttempt.Outcome.SUCCEEDED)
                self.assertEqual(revision.attempt.source_url, RELEASE_URL)
                self.assertIsNotNone(revision.attempt.retrieved_at)
                self.assertEqual(revision.attempt.parser_version, PARSER)

    def test_attempt_keeps_the_parser_notes(self) -> None:
        collect(
            [
                PublisherResult(
                    self.unemployment, OCTOBER, actual=Decimal("4.9"), evidence="table 1"
                )
            ],
            notes="Key statistics, seasonally adjusted",
        )
        attempt = FetchAttempt.objects.get()
        self.assertEqual(
            (attempt.outcome, attempt.source_url, attempt.retrieved_at, attempt.parser_version),
            (FetchAttempt.Outcome.SUCCEEDED, RELEASE_URL, RETRIEVED, PARSER),
        )
        self.assertEqual(attempt.notes, "Key statistics, seasonally adjusted\ntable 1")
        self.assertEqual(attempt.error, "")

    def test_unchanged_values_are_not_rewritten_but_the_check_is_on_record(self) -> None:
        collect(self.labour_force())
        stale = timezone.now() - timedelta(days=1)
        Event.objects.filter(pk=self.unemployment_event.pk).update(updated_at=stale)
        report = collect(self.labour_force())
        self.assertEqual([change.outcome for change in report.changes], ["unchanged", "unchanged"])
        self.assertEqual(Event.objects.get(pk=self.unemployment_event.pk).updated_at, stale)
        self.assertEqual(ResultRevision.objects.count(), 4)  # only the first pass changed values
        self.assertEqual(FetchAttempt.objects.count(), 4)  # both passes were recorded

    def test_changing_only_the_source_page_is_not_a_revision(self) -> None:
        collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
        other_page = "https://example.org/labour-force-oct-2026"
        report = record_results(
            [PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))],
            source_url=other_page,
            retrieved_at=RETRIEVED,
            parser_version=PARSER,
        )
        self.assertEqual(report.changes[0].outcome, "updated")
        self.assertEqual([changed.field for changed in report.changes[0].changes], ["source_url"])
        self.assertEqual(ResultRevision.objects.count(), 1)

    def test_numbers_may_arrive_as_text_or_floats(self) -> None:
        collect([PublisherResult(self.unemployment, OCTOBER, actual="4.9", previous=4.7)])
        event = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual((event.actual, event.previous), (Decimal("4.9"), Decimal("4.7")))

    def test_success_resets_the_collection_state(self) -> None:
        with clock():
            collect(self.labour_force())
        state = self.unemployment_event.collection_state
        self.assertEqual(
            (state.status, state.attempt_count, state.next_attempt_at, state.last_error),
            (CollectionState.Status.COLLECTED, 0, None, ""),
        )
        self.assertEqual((state.last_attempt_at, state.last_success_at), (NOW, NOW))
        self.assertEqual(
            (state.retrieved_at, state.source_url, state.parser_version),
            (RETRIEVED, RELEASE_URL, PARSER),
        )

    def test_one_unplaceable_row_rejects_the_whole_release(self) -> None:
        # Nothing is scheduled for September: the page was read against the wrong column.
        wrong_period = PublisherResult(self.unemployment, date(2026, 9, 1), actual=Decimal("4.8"))
        with self.assertRaises(CollectionError) as caught:
            collect([*self.labour_force(), wrong_period])
        self.assertEqual(
            caught.exception.problems,
            [
                "Unemployment Rate · SEP 2026: no scheduled event for this indicator "
                "and reference period"
            ],
        )
        self.assertIn("Nothing was recorded", str(caught.exception))
        self.assert_nothing_collected()

    def test_every_problem_is_reported_at_once(self) -> None:
        retired = make_indicator("Old Series", is_active=False)
        results = [
            PublisherResult("Not An Indicator", OCTOBER, actual=Decimal("1")),
            PublisherResult(retired, OCTOBER, actual=Decimal("1")),
            PublisherResult(self.unemployment, OCTOBER, actual=Decimal("NaN")),
            PublisherResult(self.unemployment, OCTOBER, previous=Decimal("Infinity")),
            PublisherResult(self.participation, OCTOBER),
        ]
        with self.assertRaises(CollectionError) as caught:
            record_results(
                results,
                source_url="",
                retrieved_at=datetime(2026, 11, 19, 11, 31),
                parser_version=" ",
            )
        self.assertEqual(
            caught.exception.problems,
            [
                "source_url is required: every automated value needs a publisher page",
                "parser_version is required",
                "retrieved_at must be a timezone-aware datetime",
                "result 1: unknown indicator 'Not An Indicator'",
                "Old Series · OCT 2026: 'Old Series' is inactive — the collector does not "
                "write to retired indicators",
                "Unemployment Rate · OCT 2026: actual must be a finite number",
                "Unemployment Rate · OCT 2026: previous must be a finite number",
                "Unemployment Rate · OCT 2026: duplicate of result 3 "
                "(same indicator and reference period)",
                "Participation Rate · OCT 2026: no actual or previous value to record",
                "Old Series · OCT 2026: no scheduled event for this indicator and reference period",
            ],
        )
        self.assert_nothing_collected()

    def test_a_bad_value_and_a_missing_event_are_reported_together(self) -> None:
        # Regression (BugBot): pass two was skipped after pass-one problems.
        unscheduled = make_indicator("Retail Trade (MoM)")
        results = [
            PublisherResult(self.unemployment, OCTOBER, actual=Decimal("NaN")),
            PublisherResult(unscheduled, OCTOBER, actual=Decimal("1")),
        ]
        with self.assertRaises(CollectionError) as caught:
            collect(results)
        self.assertEqual(
            caught.exception.problems,
            [
                "Unemployment Rate · OCT 2026: actual must be a finite number",
                "Retail Trade (MoM) · OCT 2026: no scheduled event for this indicator "
                "and reference period",
            ],
        )
        self.assert_nothing_collected()

    def test_extra_decimal_places_are_fitted_once_and_later_runs_settle(self) -> None:
        # Regression (BugBot): comparing raw publisher decimals with the rounded
        # stored value rewrote the same figure on every collection.
        page = [
            PublisherResult(
                self.unemployment,
                OCTOBER,
                actual=Decimal("4.9126"),
                previous=Decimal("4.9125"),
            )
        ]
        collect(page)
        event = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual((event.actual, event.previous), (Decimal("4.913"), Decimal("4.912")))
        self.assertEqual(
            [(r.field, r.old_value, r.new_value) for r in event.revisions.all()],
            [("actual", None, Decimal("4.913")), ("previous", None, Decimal("4.912"))],
        )

        again = collect(page)
        self.assertEqual([change.outcome for change in again.changes], ["unchanged"])
        self.assertEqual(event.revisions.count(), 2)
        self.assertEqual(event.fetch_attempts.count(), 2)  # the check is still logged

    def test_values_that_cannot_fit_the_field_are_refused_before_writing(self) -> None:
        # Regression (BugBot): these passed validation and blew up while saving.
        limit = "must fit the field (at most 12 digits, 3 decimal places)"
        results = [
            PublisherResult(self.unemployment, OCTOBER, actual=Decimal("1000000000")),
            PublisherResult(self.participation, OCTOBER, previous=Decimal("999999999.9995")),
        ]
        with self.assertRaises(CollectionError) as caught:
            collect(results)
        self.assertEqual(
            caught.exception.problems,
            [
                f"Unemployment Rate · OCT 2026: actual {limit}",
                f"Participation Rate · OCT 2026: previous {limit}",
            ],
        )
        self.assert_nothing_collected()

    def test_concurrent_edit_before_the_write_is_used_for_the_diff_and_revision(self) -> None:
        # Regression (BugBot): events loaded before the transaction could be stale.
        self.unemployment_event.actual = Decimal("4.700")
        self.unemployment_event.save(update_fields=["actual"])
        original_find_event = services.find_event

        def find_then_edit(indicator, reference_period):
            event = original_find_event(indicator, reference_period)
            # An admin edit lands after validation loaded the event.
            Event.objects.filter(pk=event.pk).update(actual=Decimal("4.800"))
            return event

        with mock.patch("events.services.find_event", side_effect=find_then_edit):
            collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
        event = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual(event.actual, Decimal("4.9"))
        (revision,) = event.revisions.all()
        self.assertEqual((revision.old_value, revision.new_value), (Decimal("4.8"), Decimal("4.9")))

    def test_event_deleted_before_the_write_is_reported_without_writing_anything(self) -> None:
        original_find_event = services.find_event

        def find_then_delete(indicator, reference_period):
            event = original_find_event(indicator, reference_period)
            Event.objects.filter(pk=event.pk).delete()
            return event

        with mock.patch("events.services.find_event", side_effect=find_then_delete):
            with self.assertRaises(CollectionError) as caught:
                collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
        self.assertEqual(
            caught.exception.problems,
            [
                "Unemployment Rate · OCT 2026: no scheduled event for this indicator "
                "and reference period"
            ],
        )
        self.assertFalse(Event.objects.filter(pk=self.unemployment_event.pk).exists())
        self.assertFalse(FetchAttempt.objects.exists())
        self.assertFalse(ResultRevision.objects.exists())
        self.assertFalse(CollectionState.objects.exists())

    def test_event_identity_changed_before_the_write_rolls_back_everything(self) -> None:
        original_find_event = services.find_event

        def find_then_move(indicator, reference_period):
            event = original_find_event(indicator, reference_period)
            if event.pk == self.unemployment_event.pk:
                Event.objects.filter(pk=event.pk).update(reference_period=date(2026, 9, 1))
            return event

        with mock.patch("events.services.find_event", side_effect=find_then_move):
            with self.assertRaises(CollectionError) as caught:
                collect(
                    [
                        PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9")),
                        PublisherResult(self.participation, OCTOBER, actual=Decimal("64.5")),
                    ]
                )
        self.assertEqual(
            caught.exception.problems,
            ["Unemployment Rate · OCT 2026: the scheduled event changed while collecting"],
        )
        self.assert_nothing_collected()
        moved = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual(moved.reference_period, date(2026, 9, 1))
        self.assertIsNone(moved.actual)

    def test_retrieved_at_must_be_an_aware_datetime(self) -> None:
        for value in (None, "2026-11-19T11:31:00+11:00", date(2026, 11, 19)):
            with self.subTest(value=value), self.assertRaises(CollectionError) as caught:
                record_results(
                    [PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))],
                    source_url=RELEASE_URL,
                    retrieved_at=value,
                    parser_version=PARSER,
                )
            self.assertEqual(
                caught.exception.problems, ["retrieved_at must be a timezone-aware datetime"]
            )
        self.assert_nothing_collected()

    def test_indicator_references_must_resolve_to_saved_indicators(self) -> None:
        unsaved = Indicator(
            name="Unsaved Series",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Test Release",
        )
        results = [
            PublisherResult(123, OCTOBER, actual=Decimal("1")),
            PublisherResult(unsaved, OCTOBER, actual=Decimal("1")),
        ]
        with self.assertRaises(CollectionError) as caught:
            collect(results)
        self.assertEqual(
            caught.exception.problems,
            [
                "result 1: indicator must be an Indicator or its exact name",
                "result 2: indicator 'Unsaved Series' is not saved",
            ],
        )
        self.assert_nothing_collected()

    def test_results_can_be_any_iterable(self) -> None:
        report = collect(iter([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))]))
        self.assertEqual(report.changes[0].outcome, "updated")

    def test_a_page_that_is_not_a_web_url_is_refused(self) -> None:
        for source_url in ("ftp://abs.gov.au/release", "not a url"):
            with self.subTest(source_url=source_url), self.assertRaises(CollectionError) as caught:
                record_results(
                    self.labour_force(),
                    source_url=source_url,
                    retrieved_at=RETRIEVED,
                    parser_version=PARSER,
                )
            self.assertEqual(caught.exception.problems, ["source_url must be a valid http(s) URL"])
        self.assert_nothing_collected()

    def test_an_empty_release_is_refused(self) -> None:
        with self.assertRaises(CollectionError) as caught:
            collect([])
        self.assertEqual(caught.exception.problems, ["no results to record"])

    def test_automated_period_alignment_matches_the_importer(self) -> None:
        quarterly = make_indicator("Quarterly Measure", frequency=Indicator.Frequency.QUARTERLY)
        self.schedule(quarterly, reference_period=date(2026, 7, 1))
        collect([PublisherResult(quarterly, date(2026, 7, 1), actual=Decimal("0.8"))])
        self.assertEqual(Event.objects.get(indicator=quarterly).actual, Decimal("0.8"))
        with self.assertRaises(CollectionError) as caught:
            collect([PublisherResult(quarterly, date(2026, 8, 1), actual=Decimal("0.9"))])
        self.assertEqual(
            caught.exception.problems,
            [
                "Quarterly Measure · Q3 2026: reference_period must start a quarter "
                "(Jan/Apr/Jul/Oct) for a quarterly indicator"
            ],
        )
        with self.assertRaises(CollectionError) as caught:
            collect([PublisherResult(self.unemployment, date(2026, 10, 2), actual=Decimal("4.9"))])
        self.assertIn("first day of the reference month", caught.exception.problems[0])

    def test_a_reference_period_that_is_not_a_date_is_refused(self) -> None:
        # A string would crash later; a datetime would be quietly cut down to a date.
        for period in ("2026-10-01", datetime(2026, 10, 1, 11, 30)):
            with self.subTest(period=period), self.assertRaises(CollectionError) as caught:
                collect([PublisherResult(self.unemployment, period, actual=Decimal("4.9"))])
            self.assertEqual(
                caught.exception.problems, ["result 1: reference_period must be a date"]
            )
        self.assert_nothing_collected()

    def test_an_error_while_writing_rolls_back_the_whole_release(self) -> None:
        record = services._record_success

        def explode_on_second(event, change, **kwargs):
            if event.pk == self.participation_event.pk:
                raise RuntimeError("database went away")
            return record(event, change, **kwargs)

        with (
            mock.patch("events.services._record_success", side_effect=explode_on_second),
            self.assertRaises(RuntimeError),
        ):
            collect(self.labour_force())
        # The first event was written in full before the second blew up.
        self.assert_nothing_collected()

    def test_dry_run_reports_without_writing(self) -> None:
        report = collect(self.labour_force(), dry_run=True)
        self.assertEqual([change.outcome for change in report.changes], ["updated", "updated"])
        self.assertIn("actual: — → 4.9", describe_changes(report.changes[0].changes))
        self.assertEqual(report.attempts, ())
        self.assert_nothing_collected()

    def test_dry_run_still_refuses_an_unsafe_release(self) -> None:
        with self.assertRaises(CollectionError):
            collect(
                [PublisherResult(self.unemployment, OCTOBER, actual=Decimal("NaN"))], dry_run=True
            )
        self.assert_nothing_collected()


class RecordFailureTests(CollectionTestCase):
    """record_failure: log why an attempt failed and when to try again."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.unemployment_event = cls.schedule(cls.unemployment, consensus=Decimal("4.5"))
        cls.participation_event = cls.schedule(cls.participation, consensus=Decimal("64.2"))

    def fail_attempt(self, events=None, **overrides) -> list[FetchAttempt]:
        options = {
            "source_url": RELEASE_URL,
            "parser_version": PARSER,
            "error": "HTTP 503 from the publisher",
            "next_attempt_at": NOW + timedelta(minutes=4),
            **overrides,
        }
        return record_failure(
            events if events is not None else [self.unemployment_event], **options
        )

    def test_failure_is_logged_and_a_retry_scheduled(self) -> None:
        with clock():
            (attempt,) = self.fail_attempt()
        self.assertEqual(attempt.event, self.unemployment_event)
        self.assertEqual(
            (
                attempt.outcome,
                attempt.error,
                attempt.source_url,
                attempt.parser_version,
                attempt.attempted_at,
            ),
            (FetchAttempt.Outcome.FAILED, "HTTP 503 from the publisher", RELEASE_URL, PARSER, NOW),
        )
        self.assertIsNone(attempt.retrieved_at)  # nothing came back to retrieve
        state = self.unemployment_event.collection_state
        self.assertEqual(
            (state.status, state.attempt_count, state.next_attempt_at, state.last_attempt_at),
            (CollectionState.Status.RETRYING, 1, NOW + timedelta(minutes=4), NOW),
        )
        self.assertEqual(
            (state.last_success_at, state.last_error), (None, "HTTP 503 from the publisher")
        )

    def test_failure_without_a_next_attempt_means_retries_are_exhausted(self) -> None:
        self.fail_attempt(next_attempt_at=None)
        state = self.unemployment_event.collection_state
        self.assertEqual(
            (state.status, state.next_attempt_at, state.attempt_count),
            (CollectionState.Status.EXHAUSTED, None, 1),
        )

    def test_each_failure_adds_one_attempt(self) -> None:
        with clock():
            self.fail_attempt()
            self.fail_attempt()
        self.assertEqual(self.unemployment_event.collection_state.attempt_count, 2)
        self.assertEqual(self.unemployment_event.fetch_attempts.count(), 2)

    def test_recording_a_failure_leaves_no_cached_state_on_the_callers_instance(self) -> None:
        # Regression: creating the state through the caller's own instance made
        # Django cache that first copy on it, hiding every later attempt.
        event = self.unemployment_event
        self.fail_attempt()
        self.assertNotIn("collection_state", event._state.fields_cache)
        self.fail_attempt()
        self.assertEqual(event.collection_state.attempt_count, 2)

    def test_a_later_success_clears_the_failure(self) -> None:
        self.fail_attempt()
        with clock():
            collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
        state = self.unemployment_event.collection_state
        self.assertEqual(
            (
                state.status,
                state.attempt_count,
                state.next_attempt_at,
                state.last_error,
                state.last_success_at,
            ),
            (CollectionState.Status.COLLECTED, 0, None, "", NOW),
        )

    def test_failure_never_touches_stored_values(self) -> None:
        self.unemployment_event.actual = Decimal("4.9")
        self.unemployment_event.source_url = RELEASE_URL
        self.unemployment_event.save()
        self.fail_attempt()
        event = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual((event.actual, event.source_url), (Decimal("4.9"), RELEASE_URL))
        self.assertEqual(ResultRevision.objects.count(), 0)
        # The state describes the last success, which this was not.
        self.assertEqual(event.collection_state.source_url, "")

    def test_the_same_event_listed_twice_counts_once(self) -> None:
        self.fail_attempt([self.unemployment_event, self.unemployment_event])
        self.assertEqual(FetchAttempt.objects.count(), 1)
        self.assertEqual(self.unemployment_event.collection_state.attempt_count, 1)

    def test_one_fetch_covering_several_events_shares_a_moment(self) -> None:
        attempts = self.fail_attempt([self.unemployment_event, self.participation_event])
        self.assertEqual(len({attempt.attempted_at for attempt in attempts}), 1)
        self.assertEqual(
            self.participation_event.collection_state.status, CollectionState.Status.RETRYING
        )

    def test_a_failure_must_say_why(self) -> None:
        with self.assertRaises(CollectionError) as caught:
            record_failure(
                [],
                source_url="not a url",
                parser_version="",
                error="  ",
                next_attempt_at=datetime(2026, 11, 19, 11, 32),
            )
        self.assertEqual(
            caught.exception.problems,
            [
                "source_url must be a valid http(s) URL",
                "parser_version is required",
                "no events to record",
                "error is required: a failed attempt must say why",
                "next_attempt_at must be a timezone-aware datetime",
            ],
        )
        self.assertEqual(FetchAttempt.objects.count(), 0)

    def test_a_non_string_failure_error_is_refused_cleanly(self) -> None:
        with self.assertRaises(CollectionError) as caught:
            record_failure(
                [self.unemployment_event],
                source_url=RELEASE_URL,
                parser_version=PARSER,
                error=123,
            )
        self.assertEqual(
            caught.exception.problems, ["error is required: a failed attempt must say why"]
        )

    def test_timestamps_must_be_aware_datetimes(self) -> None:
        with self.assertRaises(CollectionError) as caught:
            record_failure(
                [self.unemployment_event],
                source_url=RELEASE_URL,
                parser_version=PARSER,
                error="HTTP 503 from the publisher",
                next_attempt_at="tomorrow",
                retrieved_at=date(2026, 11, 19),
            )
        self.assertEqual(
            caught.exception.problems,
            [
                "retrieved_at must be a timezone-aware datetime",
                "next_attempt_at must be a timezone-aware datetime",
            ],
        )
        self.assertEqual(FetchAttempt.objects.count(), 0)

    def test_per_event_retry_bookkeeping_rolls_back_as_one_release(self) -> None:
        original_set_state = services._set_state

        def explode_on_second(event, **fields):
            if event.pk == self.participation_event.pk:
                raise RuntimeError("database went away")
            return original_set_state(event, **fields)

        with (
            mock.patch("events.services._set_state", side_effect=explode_on_second),
            self.assertRaises(RuntimeError),
        ):
            record_failure(
                [self.unemployment_event, self.participation_event],
                source_url=RELEASE_URL,
                parser_version=PARSER,
                error="publisher unavailable",
                next_attempt_delays={
                    self.unemployment_event.pk: timedelta(minutes=4),
                    self.participation_event.pk: None,
                },
            )
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)


class FakeAdapter:
    """A deterministic source release; outcomes may be exceptions or row factories."""

    source_url = RELEASE_URL
    parser_version = PARSER

    def __init__(self, *outcomes, actual=Decimal("4.9")) -> None:
        self.outcomes = list(outcomes)
        self.actual = actual
        self.calls = []

    def collect(self, events) -> SourceResult:
        self.calls.append(tuple((event.indicator.name, event.reference_period) for event in events))
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            returned = outcome(events)
            if isinstance(returned, SourceResult):
                return returned
            results = returned
        else:
            actual = self.actual if outcome is None else outcome
            results = [
                PublisherResult(event.indicator, event.reference_period, actual=actual)
                for event in events
            ]
        return SourceResult(results, RELEASE_URL, NOW, PARSER, notes="deterministic fake")


class CollectorTestCase(CollectionTestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.unemployment_event = cls.schedule(cls.unemployment, consensus=Decimal("4.5"))
        cls.participation_event = cls.schedule(cls.participation, consensus=Decimal("64.2"))

    def setUp(self) -> None:
        self.adapter = FakeAdapter()
        self.registry = AdapterRegistry()
        self.registry.register(
            source=Indicator.Source.ABS,
            source_release="Test Release",
            indicators=[self.unemployment.name, self.participation.name],
            adapter=self.adapter,
        )
        self.collector = Collector(self.registry)

    def run_at(self, moment: datetime, **options):
        with mock.patch("events.services.timezone.now", return_value=moment):
            return self.collector.run(now=moment, **options)


class CollectorEngineTests(CollectorTestCase):
    def test_first_attempt_is_exactly_two_minutes_after_release_and_idempotent(self) -> None:
        early = self.run_at(NOW - timedelta(seconds=1))
        self.assertEqual(early.event_count, 0)
        self.assertEqual(self.adapter.calls, [])

        report = self.run_at(NOW)
        self.assertEqual((report.succeeded_count, report.event_count), (1, 2))
        self.assertEqual(len(self.adapter.calls), 1)
        for event, consensus in (
            (self.unemployment_event, Decimal("4.5")),
            (self.participation_event, Decimal("64.2")),
        ):
            event.refresh_from_db()
            self.assertEqual(event.actual, Decimal("4.9"))
            self.assertEqual(event.consensus, consensus)
            self.assertEqual(event.collection_state.status, CollectionState.Status.COLLECTED)
            self.assertEqual(event.collection_state.last_attempt_at.tzinfo, UTC)

        self.run_at(NOW + timedelta(minutes=1))
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(FetchAttempt.objects.count(), 2)

    def test_only_explicitly_listed_indicators_are_eligible(self) -> None:
        registry = AdapterRegistry()
        registry.register(
            source=Indicator.Source.ABS,
            source_release="Test Release",
            indicators=[self.unemployment.name],
            adapter=self.adapter,
        )
        collector = Collector(registry)
        with mock.patch("events.services.timezone.now", return_value=NOW):
            report = collector.run(now=NOW)
        self.assertEqual(report.event_count, 1)
        self.participation_event.refresh_from_db()
        self.assertIsNone(self.participation_event.actual)
        self.assertFalse(CollectionState.objects.filter(event=self.participation_event).exists())

    def test_retired_registered_indicator_is_never_fetched_or_retried(self) -> None:
        self.participation.is_active = False
        self.participation.save(update_fields=["is_active"])
        due = self.run_at(NOW)
        self.assertEqual(due.event_count, 1)
        reconciled = self.run_at(NOW + timedelta(days=1), reconcile=True)
        self.assertEqual(reconciled.event_count, 1)
        fetched_indicators = {name for call in self.adapter.calls for name, _period in call}
        self.assertEqual(fetched_indicators, {self.unemployment.name})
        self.assertFalse(CollectionState.objects.filter(event=self.participation_event).exists())
        self.assertFalse(FetchAttempt.objects.filter(event=self.participation_event).exists())

    def test_bounded_retries_then_exhaustion_and_no_more_due_fetches(self) -> None:
        moment = NOW
        for count, delay in enumerate((4, 8, 15, 30, 60), start=1):
            self.adapter.outcomes.append(CollectionFetchError("HTTP 503 from publisher"))
            self.run_at(moment)
            state = CollectionState.objects.get(event=self.unemployment_event)
            self.assertEqual(state.attempt_count, count)
            self.assertEqual(state.status, CollectionState.Status.RETRYING)
            self.assertEqual(state.next_attempt_at, moment + timedelta(minutes=delay))
            self.assertEqual(state.next_attempt_at.tzinfo, UTC)
            moment += timedelta(minutes=delay)

        self.adapter.outcomes.append(CollectionFetchError("HTTP 503 from publisher"))
        self.run_at(moment)
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.attempt_count, 6)
        self.assertEqual(state.status, CollectionState.Status.EXHAUSTED)
        self.assertIsNone(state.next_attempt_at)
        calls = len(self.adapter.calls)
        self.run_at(moment + timedelta(days=2))
        self.assertEqual(len(self.adapter.calls), calls)
        self.unemployment_event.refresh_from_db()
        self.assertIsNone(self.unemployment_event.actual)

    def test_mixed_attempt_counts_get_independent_next_attempts(self) -> None:
        CollectionState.objects.create(
            event=self.unemployment_event,
            status=CollectionState.Status.RETRYING,
            attempt_count=5,
            next_attempt_at=NOW,
        )
        self.adapter.outcomes.append(CollectionFetchError("still unavailable"))
        self.run_at(NOW)
        exhausted = CollectionState.objects.get(event=self.unemployment_event)
        retrying = CollectionState.objects.get(event=self.participation_event)
        self.assertEqual(exhausted.status, CollectionState.Status.EXHAUSTED)
        self.assertIsNone(exhausted.next_attempt_at)
        self.assertEqual(retrying.status, CollectionState.Status.RETRYING)
        self.assertEqual(retrying.next_attempt_at, NOW + timedelta(minutes=4))
        attempts = list(FetchAttempt.objects.all())
        self.assertEqual(len(attempts), 2)
        self.assertEqual({attempt.attempted_at for attempt in attempts}, {NOW})

    def test_missed_retry_is_due_after_scheduler_downtime(self) -> None:
        CollectionState.objects.create(
            event=self.unemployment_event,
            status=CollectionState.Status.RETRYING,
            attempt_count=2,
            next_attempt_at=NOW - timedelta(days=1),
        )
        report = self.run_at(NOW, event_id=self.unemployment_event.pk)
        self.assertEqual(report.event_count, 1)
        self.assertEqual(
            CollectionState.objects.get(event=self.unemployment_event).attempt_count, 0
        )

    def test_daily_reconciliation_recovers_exhausted_event(self) -> None:
        self.adapter.outcomes.append(CollectionFetchError("not published"))
        self.run_at(NOW)
        CollectionState.objects.filter(event=self.unemployment_event).update(
            status=CollectionState.Status.EXHAUSTED, next_attempt_at=None
        )
        later = NOW + timedelta(days=1)
        report = self.run_at(later, reconcile=True)
        self.assertEqual(report.failed_count, 0)
        self.assertTrue(report.reconciliation_recorded)
        self.unemployment_event.refresh_from_db()
        self.assertEqual(self.unemployment_event.actual, Decimal("4.9"))
        self.assertEqual(
            self.unemployment_event.collection_state.status, CollectionState.Status.COLLECTED
        )
        self.assertEqual(CollectorState.objects.get(pk=1).last_reconciliation_at, later)

    def test_daily_reconciliation_records_a_revision(self) -> None:
        self.run_at(NOW)
        self.adapter.actual = Decimal("5.0")
        self.run_at(NOW + timedelta(days=1), reconcile=True)
        self.unemployment_event.refresh_from_db()
        self.assertEqual(self.unemployment_event.actual, Decimal("5.0"))
        latest = self.unemployment_event.revisions.first()
        self.assertEqual(
            (latest.field, latest.old_value, latest.new_value),
            (ResultRevision.Field.ACTUAL, Decimal("4.9"), Decimal("5.0")),
        )
        self.assertEqual(self.unemployment_event.revisions.count(), 2)

    def test_reconciliation_combines_old_missing_results_with_recent_window(self) -> None:
        self.run_at(NOW)
        old = Event.objects.create(
            indicator=self.unemployment,
            reference_period=date(2026, 6, 1),
            release_at=NOW - timedelta(days=100),
        )
        report = self.run_at(NOW + timedelta(days=100), reconcile=True)
        self.assertEqual(report.event_count, 1)
        old.refresh_from_db()
        self.assertEqual(old.actual, Decimal("4.9"))
        self.assertEqual(len(self.adapter.calls), 2)

    def test_reconciliation_groups_different_periods_into_separate_fetches(self) -> None:
        september = Event.objects.create(
            indicator=self.unemployment,
            reference_period=date(2026, 9, 1),
            release_at=NOW - timedelta(days=1),
        )
        report = self.run_at(NOW, reconcile=True)
        self.assertEqual(report.event_count, 3)
        self.assertEqual(len(self.adapter.calls), 2)
        periods = [call[0][1] for call in self.adapter.calls]
        self.assertEqual(periods, [OCTOBER, date(2026, 9, 1)])
        september.refresh_from_db()
        self.assertEqual(september.actual, Decimal("4.9"))

    def test_one_release_with_multiple_reference_periods_is_fetched_atomically(self) -> None:
        quarterly = make_indicator("Quarterly Measure", frequency=Indicator.Frequency.QUARTERLY)
        quarterly_event = self.schedule(quarterly, reference_period=date(2026, 7, 1))
        registry = AdapterRegistry()
        registry.register(
            source=Indicator.Source.ABS,
            source_release="Test Release",
            indicators=[self.unemployment.name, quarterly.name],
            adapter=self.adapter,
        )
        with mock.patch("events.services.timezone.now", return_value=NOW):
            report = Collector(registry).run(now=NOW)
        self.assertEqual(len(report.releases), 1)
        self.assertEqual(report.failed_count, 0)
        self.assertEqual(report.event_count, 2)
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(
            {period for _name, period in self.adapter.calls[0]},
            {date(2026, 7, 1), OCTOBER},
        )
        for event in (self.unemployment_event, quarterly_event):
            event.refresh_from_db()
            self.assertEqual(event.actual, Decimal("4.9"))

    def test_generator_source_results_are_not_consumed_by_coverage_validation(self) -> None:
        def source(events):
            return SourceResult(
                (
                    PublisherResult(event.indicator, event.reference_period, actual=Decimal("4.9"))
                    for event in events
                ),
                RELEASE_URL,
                NOW,
                PARSER,
            )

        self.adapter.outcomes.append(source)
        report = self.run_at(NOW)
        self.assertEqual(report.failed_count, 0)
        self.assertEqual((report.event_count, report.updated_count), (2, 2))
        for event in (self.unemployment_event, self.participation_event):
            event.refresh_from_db()
            self.assertEqual(event.actual, Decimal("4.9"))

    def test_empty_adapter_diagnostic_still_schedules_a_retry(self) -> None:
        self.adapter.outcomes.append(CollectionFetchError(""))
        report = self.run_at(NOW)
        self.assertEqual(report.failed_count, 1)
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.status, CollectionState.Status.RETRYING)
        self.assertEqual(state.attempt_count, 1)
        self.assertEqual(state.next_attempt_at, NOW + timedelta(minutes=4))
        self.assertTrue(state.last_error.strip())

    def test_retry_deadline_is_anchored_to_failure_time(self) -> None:
        later = NOW + timedelta(minutes=5)
        self.adapter.outcomes.append(CollectionFetchError("delayed"))
        with mock.patch("events.services.timezone.now", return_value=later):
            self.collector.run(now=NOW)
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.last_attempt_at, later)
        self.assertEqual(state.next_attempt_at, later + timedelta(minutes=4))

    def test_database_error_is_not_recorded_as_a_publisher_failure(self) -> None:
        from django.db import DatabaseError

        with (
            mock.patch("events.collector.record_results", side_effect=DatabaseError("locked")),
            self.assertRaises(DatabaseError),
        ):
            self.run_at(NOW)
        self.assertFalse(FetchAttempt.objects.exists())
        self.assertFalse(CollectionState.objects.exists())

    def test_dry_run_success_and_failure_write_nothing(self) -> None:
        success = self.run_at(NOW, dry_run=True)
        self.assertEqual((success.updated_count, success.event_count), (2, 2))
        self.adapter.outcomes.append(CollectionFetchError("delayed"))
        failure = self.run_at(NOW, reconcile=True, dry_run=True)
        self.assertEqual(failure.failed_count, 1)
        self.assertFalse(failure.reconciliation_recorded)
        self.assertFalse(CollectorState.objects.exists())
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)
        self.assertEqual(ResultRevision.objects.count(), 0)
        self.unemployment_event.refresh_from_db()
        self.assertIsNone(self.unemployment_event.actual)

    def test_unexpected_adapter_payload_is_not_logged_or_persisted(self) -> None:
        self.adapter.outcomes.append(RuntimeError("secret response body"))
        with self.assertLogs("events.collector", level="WARNING") as logs:
            self.run_at(NOW)
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.last_error, "unexpected RuntimeError from adapter")
        self.assertNotIn("secret response body", "\n".join(logs.output))

    def test_incomplete_adapter_response_rolls_back_the_whole_release(self) -> None:
        self.adapter.outcomes.append(
            lambda events: [PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))]
        )
        report = self.run_at(NOW)
        self.assertEqual(report.failed_count, 1)
        self.assertIn("missing result", report.releases[0].error)
        for event in (self.unemployment_event, self.participation_event):
            event.refresh_from_db()
            self.assertIsNone(event.actual)
            self.assertEqual(event.collection_state.status, CollectionState.Status.RETRYING)
        self.assertEqual(ResultRevision.objects.count(), 0)
        self.assertEqual(FetchAttempt.objects.count(), 2)

    def test_invalid_adapter_value_rolls_back_the_whole_release(self) -> None:
        self.adapter.outcomes.append(
            lambda events: [
                PublisherResult(self.unemployment, OCTOBER, actual=Decimal("NaN")),
                PublisherResult(self.participation, OCTOBER, actual=Decimal("64.5")),
            ]
        )
        report = self.run_at(NOW)
        self.assertEqual(report.failed_count, 1)
        self.assertIn("actual must be a finite number", report.releases[0].error)
        for event in (self.unemployment_event, self.participation_event):
            event.refresh_from_db()
            self.assertIsNone(event.actual)
        self.assertEqual(ResultRevision.objects.count(), 0)

    def test_one_adapter_failure_does_not_stop_another_source(self) -> None:
        other = make_indicator(
            "Other Rate", source=Indicator.Source.RBA, source_release="Other Release"
        )
        other_event = self.schedule(other)
        other_adapter = FakeAdapter(actual=Decimal("1.2"))
        self.registry.register(
            source=Indicator.Source.RBA,
            source_release="Other Release",
            indicators=[other.name],
            adapter=other_adapter,
        )
        self.adapter.outcomes.append(CollectionFetchError("ABS unavailable"))
        report = self.run_at(NOW)
        self.assertEqual((report.succeeded_count, report.failed_count), (1, 1))
        other_event.refresh_from_db()
        self.assertEqual(other_event.actual, Decimal("1.2"))
        self.unemployment_event.refresh_from_db()
        self.assertIsNone(self.unemployment_event.actual)

    def test_event_and_indicator_filters_are_narrow(self) -> None:
        self.run_at(NOW, event_id=self.unemployment_event.pk)
        self.assertEqual(
            self.adapter.calls,
            [((self.unemployment.name, OCTOBER),)],
        )
        self.run_at(NOW, indicator=self.participation.slug)
        self.assertEqual(
            self.adapter.calls[-1],
            ((self.participation.name, OCTOBER),),
        )
        self.assertEqual(FetchAttempt.objects.count(), 2)

    def test_force_refreshes_an_old_collected_event_but_not_before_release(self) -> None:
        self.run_at(NOW)
        Event.objects.filter(pk=self.unemployment_event.pk).update(
            release_at=NOW - timedelta(days=100)
        )
        ordinary = self.run_at(NOW, event_id=self.unemployment_event.pk)
        self.assertEqual(ordinary.event_count, 0)

        forced = self.run_at(NOW, event_id=self.unemployment_event.pk, force=True)

        self.assertEqual(forced.mode, "force")
        self.assertEqual(forced.event_count, 1)
        future = Event.objects.create(
            indicator=self.unemployment,
            reference_period=date(2026, 11, 1),
            release_at=NOW - timedelta(minutes=1),
        )
        early = self.run_at(NOW, event_id=future.pk, force=True)
        self.assertEqual(early.event_count, 0)
        with self.assertRaisesMessage(ValueError, "force requires"):
            self.collector.run(now=NOW, force=True)

    def test_failed_force_preserves_collected_state_and_due_exclusion(self) -> None:
        self.run_at(NOW)
        self.adapter.outcomes.append(CollectionFetchError("historical page unavailable"))

        with self.assertLogs("events.collector", level="WARNING") as logs:
            forced = self.run_at(
                NOW + timedelta(days=1),
                event_id=self.unemployment_event.pk,
                force=True,
            )

        self.assertEqual(forced.failed_count, 1)
        self.assertIn(f"attempts={self.unemployment_event.pk}:0", "\n".join(logs.output))
        self.assertEqual(forced.releases[0].exhausted_events, ())
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.status, CollectionState.Status.COLLECTED)
        self.assertEqual(state.attempt_count, 0)
        self.assertIsNone(state.next_attempt_at)
        self.assertEqual(state.last_error, "historical page unavailable")
        self.unemployment_event.refresh_from_db()
        self.assertEqual(self.unemployment_event.actual, Decimal("4.9"))
        ordinary = self.run_at(
            NOW + timedelta(days=1),
            event_id=self.unemployment_event.pk,
        )
        self.assertEqual(ordinary.event_count, 0)

    def test_failed_reconciliation_records_attempt_and_only_success_completes(self) -> None:
        self.adapter.outcomes.append(CollectionFetchError("publisher unavailable"))
        failed = self.run_at(NOW, reconcile=True)
        state = CollectorState.objects.get(pk=1)
        self.assertFalse(failed.reconciliation_recorded)
        self.assertEqual(state.last_reconciliation_attempt_at, NOW)
        self.assertIsNone(state.last_reconciliation_at)
        self.assertEqual(state.reconciliation_failure_count, 1)
        self.assertFalse(reconciliation_due(NOW + timedelta(minutes=14)))
        self.assertTrue(reconciliation_due(NOW + timedelta(minutes=15)))

        succeeded = self.run_at(NOW + timedelta(minutes=15), reconcile=True)
        state.refresh_from_db()
        self.assertTrue(succeeded.reconciliation_recorded)
        self.assertEqual(state.last_reconciliation_at, NOW + timedelta(minutes=15))
        self.assertEqual(state.reconciliation_failure_count, 0)
        self.assertFalse(reconciliation_due(NOW + timedelta(minutes=30)))

    def test_failed_attempt_after_earlier_success_does_not_cover_today(self) -> None:
        previous_day = NOW - timedelta(days=1)
        self.run_at(previous_day, reconcile=True)
        self.adapter.outcomes.append(CollectionFetchError("publisher unavailable"))

        failed = self.run_at(NOW, reconcile=True)

        state = CollectorState.objects.get(pk=1)
        self.assertFalse(failed.reconciliation_recorded)
        self.assertEqual(state.last_reconciliation_attempt_at, NOW)
        self.assertEqual(state.last_reconciliation_at, previous_day)
        self.assertEqual(
            state.last_reconciliation_for_date,
            timezone.localtime(previous_day).date(),
        )
        self.assertFalse(reconciliation_due(NOW + timedelta(minutes=14)))
        self.assertTrue(reconciliation_due(NOW + timedelta(minutes=15)))

    def test_reconciliation_bounds_failed_full_sweeps_until_the_next_sydney_day(self) -> None:
        for attempt in range(3):
            moment = NOW + timedelta(minutes=15 * attempt)
            self.adapter.outcomes.append(CollectionFetchError("permanent mapping change"))
            report = self.run_at(moment, reconcile=True)
            state = CollectorState.objects.get(pk=1)
            self.assertEqual(report.failed_count, 1)
            self.assertEqual(state.reconciliation_failure_count, attempt + 1)
            self.assertIsNone(state.last_reconciliation_at)

        self.assertFalse(reconciliation_due(NOW + timedelta(minutes=45)))
        self.assertFalse(reconciliation_due(NOW + timedelta(hours=10)))
        self.assertTrue(reconciliation_due(NOW + timedelta(days=1)))

    def test_reconciliation_completion_uses_the_actual_sydney_completion_day(self) -> None:
        started = sydney_datetime(2026, 12, 16, 23, 59)
        completed = sydney_datetime(2026, 12, 17, 0, 1)
        with mock.patch("events.collector.timezone.now", return_value=completed):
            report = self.collector.run(now=started, reconcile=True)

        state = CollectorState.objects.get(pk=1)
        self.assertTrue(report.reconciliation_recorded)
        self.assertEqual(state.last_reconciliation_attempt_at, started)
        self.assertEqual(state.last_reconciliation_at, completed)
        self.assertEqual(state.last_reconciliation_for_date, date(2026, 12, 16))
        self.assertFalse(reconciliation_due(completed + timedelta(minutes=30)))
        self.assertTrue(reconciliation_due(sydney_datetime(2026, 12, 17, 3, 0)))
        self.assertTrue(reconciliation_due(sydney_datetime(2026, 12, 18, 3, 0)))

    def test_filtered_reconciliation_does_not_complete_global_daily_sweep(self) -> None:
        filtered = self.run_at(NOW, reconcile=True, event_id=self.unemployment_event.pk)
        self.assertFalse(filtered.reconciliation_recorded)
        self.assertFalse(CollectorState.objects.exists())
        full = self.run_at(NOW + timedelta(days=1), reconcile=True)
        self.assertTrue(full.reconciliation_recorded)
        self.assertEqual(CollectorState.objects.count(), 1)

    def test_dst_transition_uses_elapsed_utc_minutes(self) -> None:
        event = Event.objects.create(
            indicator=self.unemployment,
            reference_period=date(2026, 9, 1),
            release_at=sydney_datetime(2026, 10, 4, 1, 59),
        )
        due = event.release_at.astimezone(UTC) + timedelta(minutes=2)
        # Sydney jumps 02:00 -> 03:00; two elapsed minutes after 01:59 is 03:01.
        self.assertEqual(timezone.localtime(due).strftime("%Y-%m-%d %H:%M"), "2026-10-04 03:01")
        report = self.run_at(due, event_id=event.pk)
        self.assertEqual(report.event_count, 1)
        event.refresh_from_db()
        self.assertEqual(event.release_at.tzinfo, UTC)
        self.assertEqual(event.collection_state.last_attempt_at, due)

    def test_midnight_month_crossover(self) -> None:
        event = Event.objects.create(
            indicator=self.unemployment,
            reference_period=date(2026, 11, 1),
            release_at=sydney_datetime(2026, 12, 1, 0, 1),
        )
        due = event.release_at.astimezone(UTC) + timedelta(minutes=2)
        self.run_at(due, event_id=event.pk)
        event.refresh_from_db()
        self.assertEqual(event.actual, Decimal("4.9"))
        self.assertEqual(timezone.localtime(event.collection_state.last_attempt_at).minute, 3)


class ReconciliationScheduleTests(TestCase):
    def test_sydney_daily_schedule_and_downtime_recovery(self) -> None:
        with self.settings(COLLECTOR_RECONCILIATION_TIME="03:00"):
            self.assertFalse(reconciliation_due(sydney_datetime(2026, 12, 16, 2, 59)))
            due = sydney_datetime(2026, 12, 16, 3, 0)
            self.assertTrue(reconciliation_due(due))
            CollectorState.objects.create(pk=1, last_reconciliation_at=due)
            self.assertFalse(reconciliation_due(sydney_datetime(2026, 12, 16, 23, 59)))
            self.assertFalse(reconciliation_due(sydney_datetime(2026, 12, 17, 2, 59)))
            self.assertTrue(reconciliation_due(sydney_datetime(2026, 12, 17, 3, 0)))

    def test_manual_reconciliation_counts_for_its_sydney_date(self) -> None:
        CollectorState.objects.create(
            pk=1, last_reconciliation_at=sydney_datetime(2026, 12, 16, 1, 0)
        )
        with self.settings(COLLECTOR_RECONCILIATION_TIME="03:00"):
            self.assertFalse(reconciliation_due(sydney_datetime(2026, 12, 16, 4, 0)))
            self.assertTrue(reconciliation_due(sydney_datetime(2026, 12, 17, 3, 0)))


class RefreshResultsCommandTests(CollectorTestCase):
    def invoke(self, *args, lock_path: Path):
        out, err = StringIO(), StringIO()
        with (
            self.settings(COLLECTOR_LOCK_PATH=lock_path),
            mock.patch(
                "events.management.commands.refresh_results.Collector",
                return_value=self.collector,
            ),
            mock.patch("events.management.commands.refresh_results.timezone.now", return_value=NOW),
            mock.patch("events.services.timezone.now", return_value=NOW),
        ):
            management.call_command("refresh_results", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_dry_run_output_and_no_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out, err = self.invoke("--dry-run", lock_path=Path(tmp) / "collector.lock")
        self.assertIn("DRY RUN UPDATED", out)
        self.assertIn("Due results: 1 releases previewed, 0 failed", out)
        self.assertEqual(err, "")
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)

    def test_overlapping_command_exits_before_fetching_or_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            with CollectorLock(path) as acquired:
                self.assertTrue(acquired)
                out, err = self.invoke(lock_path=path)
        self.assertIn("Collector already running; no work performed", out)
        self.assertEqual(err, "")
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)

    def test_overlapping_runner_also_exits_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.runner.lock"
            with RunnerLock(path) as acquired:
                self.assertTrue(acquired)
                out, err = self.invoke("--run", lock_path=Path(tmp) / "collector.lock")
        self.assertIn("Collector runner already running; no work performed", out)
        self.assertNotIn("runner started", out)
        self.assertEqual(err, "")
        self.assertEqual(self.adapter.calls, [])

    def test_runner_lock_does_not_block_a_one_shot_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with RunnerLock(Path(tmp) / "collector.runner.lock") as acquired:
                self.assertTrue(acquired)
                out, err = self.invoke("--dry-run", lock_path=Path(tmp) / "collector.lock")
        self.assertIn("DRY RUN UPDATED", out)
        self.assertEqual(err, "")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_runner_skips_a_pass_while_a_one_shot_holds_the_collection_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            with (
                CollectorLock(path) as acquired,
                mock.patch(
                    "events.management.commands.refresh_results.time.sleep",
                    side_effect=KeyboardInterrupt,
                ),
            ):
                self.assertTrue(acquired)
                out, err = self.invoke("--run", lock_path=path)
        self.assertIn("Collection pass already running; will retry next interval", out)
        self.assertIn("Collector runner stopped", out)
        self.assertEqual(err, "")
        self.assertEqual(self.adapter.calls, [])

    def test_runner_reconciles_then_checks_due_work_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch(
                    "events.management.commands.refresh_results.reconciliation_due",
                    return_value=True,
                ),
                mock.patch(
                    "events.management.commands.refresh_results.time.sleep",
                    side_effect=KeyboardInterrupt,
                ),
            ):
                out, err = self.invoke("--run", lock_path=Path(tmp) / "collector.lock")
        self.assertIn("Collector runner started", out)
        self.assertIn("Reconcile results: 1 releases collected", out)
        self.assertIn("Daily reconciliation completion recorded", out)
        self.assertIn("Collector runner stopped", out)
        self.assertEqual(err, "")
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertTrue(CollectorState.objects.exists())

    def test_runner_uses_start_to_start_minute_cadence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch(
                    "events.management.commands.refresh_results.reconciliation_due",
                    return_value=False,
                ),
                mock.patch(
                    "events.management.commands.refresh_results.time.monotonic",
                    side_effect=[100.0, 105.0],
                ),
                mock.patch(
                    "events.management.commands.refresh_results.time.sleep",
                    side_effect=KeyboardInterrupt,
                ) as sleep,
            ):
                out, err = self.invoke("--run", lock_path=Path(tmp) / "collector.lock")
        self.assertIn("Collector runner stopped", out)
        self.assertEqual(err, "")
        sleep.assert_called_once_with(55.0)

    def test_runner_survives_a_failed_tick_and_releases_its_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            with (
                mock.patch(
                    "events.management.commands.refresh_results.reconciliation_due",
                    return_value=False,
                ),
                mock.patch.object(self.collector, "run", side_effect=[RuntimeError("boom")]),
                mock.patch(
                    "events.management.commands.refresh_results.time.sleep",
                    side_effect=KeyboardInterrupt,
                ),
                mock.patch("events.management.commands.refresh_results.logger") as logged,
            ):
                out, err = self.invoke("--run", lock_path=path)
            with CollectorLock(path) as acquired:
                self.assertTrue(acquired)
            with RunnerLock(Path(tmp) / "collector.runner.lock") as acquired:
                self.assertTrue(acquired)
        self.assertIn("Collector runner started", out)
        self.assertIn("Collector tick failed (RuntimeError)", err)
        self.assertNotIn("boom", err)
        self.assertIn("Collector runner stopped", out)
        logged.error.assert_called_once_with("Collector tick failed: %s", "RuntimeError")

    def test_one_shot_failure_records_state_and_exits_nonzero(self) -> None:
        self.adapter.outcomes.append(CollectionFetchError("publisher delayed"))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesMessage(CommandError, "failed for 1 release"):
                self.invoke(lock_path=Path(tmp) / "collector.lock")
        state = CollectionState.objects.get(event=self.unemployment_event)
        self.assertEqual(state.status, CollectionState.Status.RETRYING)
        self.assertEqual(state.last_error, "publisher delayed")

    def test_exhaustion_alert_is_actionable_and_not_repeated_by_reconciliation(self) -> None:
        self.collector.retry_delays = (timedelta(minutes=4),)
        CollectionState.objects.create(
            event=self.unemployment_event,
            status=CollectionState.Status.RETRYING,
            attempt_count=1,
            next_attempt_at=NOW,
        )
        self.adapter.outcomes.append(CollectionFetchError("still unavailable"))
        with (
            self.settings(
                COLLECTOR_ALERT_EMAIL="maintainer@example.com",
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            with self.assertRaises(CommandError):
                self.invoke(lock_path=Path(tmp) / "collector.lock")
            self.assertEqual(len(mail.outbox), 1)
            message = mail.outbox[0]
            self.assertEqual(message.to, ["maintainer@example.com"])
            self.assertIn(f"Event: {self.unemployment_event}", message.body)
            self.assertIn(
                f"--event-id {self.unemployment_event.pk} --force",
                message.body,
            )
            self.adapter.outcomes.append(CollectionFetchError("still unavailable"))
            with self.assertRaises(CommandError):
                self.invoke(
                    "--reconcile",
                    "--event-id",
                    self.unemployment_event.pk,
                    lock_path=Path(tmp) / "collector.lock",
                )
        self.assertEqual(len(mail.outbox), 1)

    def test_alert_delivery_failure_does_not_replace_collection_result(self) -> None:
        self.collector.retry_delays = (timedelta(minutes=4),)
        CollectionState.objects.create(
            event=self.unemployment_event,
            status=CollectionState.Status.RETRYING,
            attempt_count=1,
            next_attempt_at=NOW,
        )
        self.adapter.outcomes.append(CollectionFetchError("still unavailable"))
        with (
            self.settings(COLLECTOR_ALERT_EMAIL="maintainer@example.com"),
            mock.patch(
                "events.management.commands.refresh_results.send_mail",
                side_effect=RuntimeError("SMTP credentials"),
            ),
            mock.patch("events.management.commands.refresh_results.logger") as logged,
            tempfile.TemporaryDirectory() as tmp,
        ):
            with self.assertRaisesMessage(CommandError, "failed for 1 release"):
                self.invoke(lock_path=Path(tmp) / "collector.lock")
        logged.error.assert_called_once_with(
            "Collector exhaustion alert failed: %s", "RuntimeError"
        )
        self.assertEqual(
            CollectionState.objects.get(event=self.unemployment_event).status,
            CollectionState.Status.EXHAUSTED,
        )

    def test_process_crash_releases_the_persistent_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collector.lock"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    (
                        "import fcntl, os, sys; "
                        "handle = open(sys.argv[1], 'a+'); "
                        "fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB); "
                        "os._exit(1)"
                    ),
                    str(path),
                ],
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            with CollectorLock(path) as acquired:
                self.assertTrue(acquired)

    def test_run_rejects_one_shot_options(self) -> None:
        for args in (
            ("--run", "--dry-run"),
            ("--run", "--reconcile"),
            ("--run", "--event-id", 1),
            ("--run", "--force"),
        ):
            with self.subTest(args=args), self.assertRaises(CommandError):
                self.invoke(*args, lock_path=Path(tempfile.gettempdir()) / "unused.lock")
        with self.assertRaisesMessage(CommandError, "--force requires"):
            self.invoke("--force", lock_path=Path(tempfile.gettempdir()) / "unused.lock")


class ProductionEntrypointTests(TestCase):
    def test_single_container_supervises_web_and_collector_after_migrations(self) -> None:
        script = (Path(__file__).resolve().parents[1] / "docker-entrypoint.sh").read_text()
        migrate = script.index("python manage.py migrate --noinput")
        collector = script.index("python manage.py refresh_results --run &")
        web = script.index("gunicorn config.wsgi:application")
        self.assertLess(migrate, collector)
        self.assertLess(migrate, web)
        self.assertIn('wait -n "$collector_pid" "$web_pid"', script)
        self.assertIn("trap shutdown TERM INT", script)


class CollectionAuditModelTests(CollectionTestCase):
    """The audit models: relationships, delete protection and timestamp storage."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.unemployment_event = cls.schedule(cls.unemployment, consensus=Decimal("4.5"))

    def test_event_links_to_its_state_attempts_and_revisions(self) -> None:
        attempt = self.collect_one()
        record_failure(
            [self.unemployment_event],
            source_url=RELEASE_URL,
            parser_version=PARSER,
            error="HTTP 503 from the publisher",
            next_attempt_at=None,
        )
        event = Event.objects.get(pk=self.unemployment_event.pk)
        self.assertEqual(event.collection_state, CollectionState.objects.get(event=event))
        self.assertEqual(
            [a.outcome for a in event.fetch_attempts.all()],  # newest first
            [FetchAttempt.Outcome.FAILED, FetchAttempt.Outcome.SUCCEEDED],
        )
        self.assertEqual(list(event.revisions.all()), list(attempt.revisions.all()))
        (revision,) = attempt.revisions.all()
        self.assertEqual(revision.event, event)
        self.assertEqual(str(revision), "Unemployment Rate - OCT 2026 · actual: — → 4.900")
        self.assertEqual(
            str(event.collection_state), "Unemployment Rate - OCT 2026 · Retries exhausted"
        )

    def test_deleting_an_event_deletes_its_state(self) -> None:
        CollectionState.objects.create(
            event=self.unemployment_event, status=CollectionState.Status.COLLECTED
        )
        self.unemployment_event.delete()
        self.assertFalse(CollectionState.objects.exists())

    def test_audit_rows_protect_their_event(self) -> None:
        self.collect_one()
        with self.assertRaises(ProtectedError):
            self.unemployment_event.delete()

    def test_revisions_protect_their_attempt(self) -> None:
        attempt = self.collect_one()
        with self.assertRaises(ProtectedError):
            attempt.delete()

    def test_timestamps_round_trip_as_aware_utc(self) -> None:
        # 11:31 in Sydney is 01:31 UTC under AEST and 00:31 UTC under AEDT.
        june = self.schedule(self.unemployment, reference_period=date(2026, 6, 1))
        for event, moment, utc_hour in (
            (june, sydney_datetime(2026, 7, 16, 11, 31), 1),
            (self.unemployment_event, sydney_datetime(2026, 11, 19, 11, 31), 0),
        ):
            with self.subTest(moment=moment):
                period = event.reference_period
                with mock.patch("events.services.timezone.now", return_value=moment):
                    record_results(
                        [PublisherResult(self.unemployment, period, actual=Decimal("4.9"))],
                        source_url=RELEASE_URL,
                        retrieved_at=moment,
                        parser_version=PARSER,
                    )
                attempt = FetchAttempt.objects.get(event=event)
                stored = (
                    attempt.attempted_at,
                    attempt.retrieved_at,
                    event.collection_state.last_attempt_at,
                    event.collection_state.last_success_at,
                    event.collection_state.retrieved_at,
                )
                for value in stored:
                    self.assertEqual(value, moment)
                    self.assertEqual(value.tzinfo, UTC)
                    self.assertEqual(value.hour, utc_hour)

    def test_one_revision_per_field_per_attempt(self) -> None:
        attempt = self.collect_one()
        with self.assertRaises(IntegrityError):
            ResultRevision.objects.create(
                event=self.unemployment_event,
                attempt=attempt,
                field=ResultRevision.Field.ACTUAL,
                new_value=Decimal("1"),
            )

    def test_migrations_match_the_models(self) -> None:
        # A drifted migration would ship a schema that differs from the models.
        out = StringIO()
        management.call_command("makemigrations", "events", "--check", "--dry-run", stdout=out)
        self.assertIn("No changes detected", out.getvalue())


class FakeHttpResponse:
    def __init__(self, body=b"", *, status=200, headers=None, url=RELEASE_URL) -> None:
        self._body = BytesIO(body)
        self.status = status
        self.headers = headers or {}
        self.url = url
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def geturl(self):
        return self.url

    def read(self, size):
        self.read_sizes.append(size)
        return self._body.read(size)

    def close(self):
        pass


class FakeOpener:
    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class HttpClientTests(TestCase):
    def test_timeout_conditional_headers_and_response_snapshot(self) -> None:
        response = FakeHttpResponse(b"4.9", headers={"ETag": '"v1"'})
        opener = FakeOpener(response)
        client = HttpClient(opener=opener)
        with mock.patch("events.http.timezone.now", return_value=NOW):
            result = client.get(
                RELEASE_URL, etag='"old"', last_modified="Wed, 16 Dec 2026 00:00:00 GMT"
            )
        self.assertEqual(opener.timeouts, [15.0])
        request = opener.requests[0]
        self.assertEqual(request.get_header("If-none-match"), '"old"')
        self.assertEqual(request.get_header("If-modified-since"), "Wed, 16 Dec 2026 00:00:00 GMT")
        self.assertEqual((result.body, result.status, result.retrieved_at), (b"4.9", 200, NOW))
        self.assertFalse(result.not_modified)
        with self.assertRaises(TypeError):
            result.headers["ETag"] = "changed"

    def test_not_modified_response_has_no_body(self) -> None:
        opener = FakeOpener(FakeHttpResponse(status=304))
        result = HttpClient(opener=opener).get(RELEASE_URL)
        self.assertTrue(result.not_modified)
        self.assertEqual((result.status, result.body), (304, b""))

    def test_declared_and_streamed_oversized_responses_are_rejected(self) -> None:
        declared = FakeHttpResponse(b"tiny", headers={"Content-Length": "5000"})
        with self.assertRaises(ResponseTooLarge):
            HttpClient(HttpPolicy(max_response_bytes=10), opener=FakeOpener(declared)).get(
                RELEASE_URL
            )
        self.assertEqual(declared.read_sizes, [])

        streamed = FakeHttpResponse(b"12345")
        with self.assertRaises(ResponseTooLarge):
            HttpClient(HttpPolicy(max_response_bytes=4), opener=FakeOpener(streamed)).get(
                RELEASE_URL
            )
        self.assertLessEqual(max(streamed.read_sizes), 5)

    def test_client_paces_requests_including_the_wait_after_first_request(self) -> None:
        opener = FakeOpener(FakeHttpResponse(b"one"), FakeHttpResponse(b"two"))
        clock = mock.Mock(side_effect=[0.0, 0.2, 1.0])
        sleep = mock.Mock()
        client = HttpClient(opener=opener, clock=clock, sleep=sleep)
        client.get(RELEASE_URL)
        client.get(RELEASE_URL)
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 0.8)
        self.assertEqual(len(opener.requests), 2)

    def test_network_diagnostic_excludes_query_and_exception_payload(self) -> None:
        secret_url = "https://example.org/release?token=secret"
        opener = FakeOpener(urllib.error.URLError("response body and token=secret"))
        with self.assertRaises(HttpError) as caught:
            HttpClient(opener=opener).get(secret_url)
        message = str(caught.exception)
        self.assertIn("https://example.org/release", message)
        for secret in ("token", "response body"):
            self.assertNotIn(secret, message)

    def test_only_http_and_https_urls_without_credentials_are_accepted(self) -> None:
        opener = FakeOpener()
        client = HttpClient(opener=opener)
        for url in (
            "file:///etc/passwd",
            "ftp://example.org/release",
            "data:text/plain,secret",
            "https://user:password@example.org/release",
            "https://",
            "not a url",
            "https://example.org/release\nX-Secret: yes",
        ):
            with self.subTest(url=url), self.assertRaises(HttpError):
                client.get(url)
        self.assertEqual(opener.requests, [])

    def test_redirect_to_an_unsupported_url_is_refused(self) -> None:
        response = FakeHttpResponse(b"body", url="file:///etc/passwd")
        with self.assertRaises(HttpError) as caught:
            HttpClient(opener=FakeOpener(response)).get(RELEASE_URL)
        self.assertIn("redirected to an unsupported or malformed URL", str(caught.exception))

    def test_conditional_headers_reject_newlines(self) -> None:
        opener = FakeOpener()
        with self.assertRaises(HttpError):
            HttpClient(opener=opener).get(RELEASE_URL, etag='"v1"\r\nX-Secret: yes')
        with self.assertRaises(HttpError):
            HttpClient(opener=opener).get(RELEASE_URL, last_modified="today\nbad")
        self.assertEqual(opener.requests, [])

    def test_request_exceeding_the_overall_deadline_before_open_is_refused(self) -> None:
        response = FakeHttpResponse(b"body")
        opener = FakeOpener(response)
        deadline_clock = mock.Mock(side_effect=[0.0, 2.0])
        with self.assertRaises(HttpError) as caught:
            HttpClient(
                HttpPolicy(deadline_seconds=1),
                opener=opener,
                deadline_clock=deadline_clock,
            ).get(RELEASE_URL)
        self.assertIn("exceeded the 1-second deadline", str(caught.exception))
        self.assertEqual(opener.requests, [])
        self.assertEqual(response.read_sizes, [])

    def test_response_setup_past_the_deadline_is_refused(self) -> None:
        response = FakeHttpResponse(status=304)
        opener = FakeOpener(response)
        deadline_clock = mock.Mock(side_effect=[0.0, 0.0, 2.0])
        with self.assertRaises(HttpError) as caught:
            HttpClient(
                HttpPolicy(deadline_seconds=1),
                opener=opener,
                deadline_clock=deadline_clock,
            ).get(RELEASE_URL)
        self.assertIn("Response from", str(caught.exception))
        self.assertIn("exceeded the 1-second deadline", str(caught.exception))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(response.read_sizes, [])

    def test_body_reading_past_the_deadline_is_refused(self) -> None:
        response = FakeHttpResponse(b"body")
        opener = FakeOpener(response)
        deadline_clock = mock.Mock(side_effect=[0.0, 0.0, 0.0, 2.0])
        with self.assertRaises(HttpError) as caught:
            HttpClient(
                HttpPolicy(deadline_seconds=1),
                opener=opener,
                deadline_clock=deadline_clock,
            ).get(RELEASE_URL)
        self.assertIn("Response from", str(caught.exception))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(response.read_sizes, [])

    def test_open_timeout_is_bounded_by_the_remaining_deadline(self) -> None:
        response = FakeHttpResponse(b"ok")
        opener = FakeOpener(response)
        deadline_clock = mock.Mock(side_effect=[0.0, 7.0, 7.0, 7.0, 7.0])
        result = HttpClient(
            HttpPolicy(timeout_seconds=15, deadline_seconds=10),
            opener=opener,
            deadline_clock=deadline_clock,
        ).get(RELEASE_URL)
        self.assertEqual(opener.timeouts, [3.0])
        self.assertEqual(result.body, b"ok")

    def test_redirect_handler_uses_the_remaining_deadline(self) -> None:
        from .http import _DeadlineRedirectHandler

        handler = _DeadlineRedirectHandler()
        request = urllib.request.Request(RELEASE_URL)
        request.timeout = 15
        request._collector_deadline = 10.0
        request._collector_deadline_clock = lambda: 7.0
        new = handler.redirect_request(
            request, BytesIO(b""), 302, "Found", {}, "https://example.org/next"
        )
        self.assertEqual(request.timeout, 3.0)
        self.assertEqual(new._collector_deadline, 10.0)

        expired = urllib.request.Request(RELEASE_URL)
        expired.timeout = 15
        expired._collector_deadline = 10.0
        expired._collector_deadline_clock = lambda: 11.0
        with self.assertRaises(HttpError):
            handler.redirect_request(
                expired, BytesIO(b""), 302, "Found", {}, "https://example.org/next"
            )

    def test_policy_rejects_unsafe_limits(self) -> None:
        for options in (
            {"timeout_seconds": 0},
            {"deadline_seconds": 0},
            {"min_interval_seconds": float("inf")},
            {"max_response_bytes": 0},
            {"user_agent": " "},
            {"user_agent": "agent\r\nX-Secret: yes"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                HttpPolicy(**options)


class EventListViewTests(TestCase):
    """The home page: chronological list with tabs, filters, paging, htmx partials.

    Membership assertions go through response.context["page"] — the indicator
    dropdown lists every active indicator, so HTML string checks would lie.
    """

    def setUp(self) -> None:
        def indicator(name: str, source: str = Indicator.Source.ABS) -> Indicator:
            return Indicator.objects.create(
                name=name,
                frequency=Indicator.Frequency.MONTHLY,
                measure=Indicator.Measure.LEVEL,
                unit="%",
                source=source,
                source_release="Test Release",
            )

        self.abs_retail = indicator("Retail Trade (MoM)")
        self.abs_labour = indicator("Labour Force Unemployment Rate")
        self.abs_participation = indicator("Participation Rate")
        self.rba_cash_rate = indicator("Cash Rate Target", Indicator.Source.RBA)

        # Sydney-midnight boundary: the same split the view uses.
        self.today_mid = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        self.past_event = Event.objects.create(  # released yesterday evening
            indicator=self.abs_retail,
            reference_period=(self.today_mid - timedelta(days=35)).date(),
            release_at=self.today_mid - timedelta(hours=3),
            actual=Decimal("4.100"),
            consensus=Decimal("4.200"),
            previous=Decimal("4.000"),
        )
        self.today_released = Event.objects.create(  # published this morning
            indicator=self.abs_labour,
            reference_period=(self.today_mid - timedelta(days=34)).date(),
            release_at=self.today_mid + timedelta(hours=1),
            actual=Decimal("3.900"),
            consensus=Decimal("4.000"),
            previous=Decimal("4.100"),
        )
        self.today_upcoming = Event.objects.create(  # later today
            indicator=self.abs_participation,
            reference_period=(self.today_mid - timedelta(days=33)).date(),
            release_at=self.today_mid + timedelta(hours=23),
            consensus=Decimal("66.100"),
            previous=Decimal("65.900"),
        )
        self.tomorrow_event = Event.objects.create(
            indicator=self.rba_cash_rate,
            reference_period=(self.today_mid - timedelta(days=32)).date(),
            release_at=self.today_mid + timedelta(hours=25),
            consensus=Decimal("3.850"),
            previous=Decimal("3.600"),
        )
        # Pagination filler: several releases beyond tomorrow.
        self.extras = [
            Event.objects.create(
                indicator=self.abs_retail,
                reference_period=(self.today_mid - timedelta(days=20 - i)).date(),
                release_at=self.today_mid + timedelta(days=30 + i),
                consensus=Decimal("1.000"),
            )
            for i in range(3)
        ]

    def _pks(self, response) -> set:
        return set(response.context["page"].object_list.values_list("pk", flat=True))

    def test_default_tab_is_upcoming_including_today(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        pks = self._pks(response)
        self.assertIn(self.today_released.pk, pks)  # today, already released
        self.assertIn(self.today_upcoming.pk, pks)  # today, later today
        self.assertIn(self.tomorrow_event.pk, pks)
        self.assertNotIn(self.past_event.pk, pks)

    def test_past_tab(self) -> None:
        response = self.client.get("/", {"tab": "past"})
        pks = self._pks(response)
        self.assertIn(self.past_event.pk, pks)
        self.assertNotIn(self.today_released.pk, pks)
        self.assertNotIn(self.tomorrow_event.pk, pks)

    def test_all_tab(self) -> None:
        response = self.client.get("/", {"tab": "all"})
        pks = self._pks(response)
        for event in (
            self.past_event,
            self.today_released,
            self.today_upcoming,
            self.tomorrow_event,
        ):
            self.assertIn(event.pk, pks)

    def test_invalid_tab_falls_back_to_upcoming(self) -> None:
        response = self.client.get("/", {"tab": "nonsense"})
        pks = self._pks(response)
        self.assertIn(self.tomorrow_event.pk, pks)
        self.assertNotIn(self.past_event.pk, pks)

    def test_source_filter(self) -> None:
        response = self.client.get("/", {"tab": "all", "source": "rba"})
        pks = self._pks(response)
        self.assertIn(self.tomorrow_event.pk, pks)
        self.assertNotIn(self.today_released.pk, pks)

    def test_invalid_source_is_ignored(self) -> None:
        response = self.client.get("/", {"tab": "all", "source": "not-a-source"})
        pks = self._pks(response)
        self.assertIn(self.tomorrow_event.pk, pks)
        self.assertIn(self.today_released.pk, pks)

    def test_source_change_drops_conflicting_indicator(self) -> None:
        # Stale indicator from a previous selection (or an old bookmark) must
        # not AND against the newly chosen source and empty the calendar.
        response = self.client.get(
            "/", {"tab": "all", "source": "rba", "indicator": self.abs_participation.slug}
        )
        pks = self._pks(response)
        self.assertIn(self.tomorrow_event.pk, pks)  # RBA event still listed
        self.assertNotIn(self.today_upcoming.pk, pks)  # ABS indicator not applied
        self.assertEqual(response.context["indicator"], "")  # form matches query

    def test_matching_source_and_indicator_still_filter(self) -> None:
        response = self.client.get(
            "/", {"tab": "all", "source": "abs", "indicator": self.abs_participation.slug}
        )
        self.assertEqual(self._pks(response), {self.today_upcoming.pk})

    def test_indicator_filter(self) -> None:
        response = self.client.get("/", {"tab": "all", "indicator": self.abs_participation.slug})
        self.assertEqual(self._pks(response), {self.today_upcoming.pk})

    def test_inactive_indicator_hidden(self) -> None:
        self.abs_retail.is_active = False
        self.abs_retail.save()
        response = self.client.get("/", {"tab": "all"})
        self.assertNotIn(self.past_event.pk, self._pks(response))

    def test_pagination(self) -> None:
        with mock.patch("events.views.PAGE_SIZE", 3):
            response = self.client.get("/", {"tab": "all"})
            self.assertEqual(len(response.context["page"].object_list), 3)
            page_one = self._pks(response)
            self.assertEqual(response.context["page"].paginator.num_pages, 3)

            response = self.client.get("/", {"tab": "all", "page": 3})
            page_three = self._pks(response)
            self.assertNotIn(self.past_event.pk, page_one)
            self.assertIn(self.past_event.pk, page_three)  # oldest on the last page

    def test_full_page_vs_htmx_partial(self) -> None:
        full = self.client.get("/")
        self.assertContains(full, 'class="site-nav"')
        self.assertContains(full, 'id="event-list"')

        partial = self.client.get("/", HTTP_HX_REQUEST="true")
        self.assertEqual(partial.status_code, 200)
        self.assertNotContains(partial, 'class="site-nav"')
        self.assertContains(partial, 'id="event-list"')

    def test_upcoming_rows_show_forecast_not_actual(self) -> None:
        response = self.client.get("/")
        self.assertContains(response, "3.85%")  # consensus
        self.assertContains(response, "3.6%")  # previous
        self.assertContains(response, 'class="pending"')  # actual placeholder
        # The yesterday release is not on this tab at all — its consensus
        # (unique to it) must be absent (today's released event legitimately
        # shows its actual: it IS on the Upcoming tab).
        self.assertNotContains(response, "4.2%")

    def test_past_rows_show_actual_and_signed_surprise(self) -> None:
        response = self.client.get("/", {"tab": "past"})
        self.assertContains(response, "4.1%")  # actual
        self.assertContains(response, "miss")  # below-consensus colour class
        self.assertContains(response, "-0.1% vs forecast")  # signed surprise

    def test_today_rows_highlighted(self) -> None:
        response = self.client.get("/")
        self.assertContains(response, "row-today")

    def test_empty_state_renders(self) -> None:
        response = self.client.get("/", {"tab": "past", "indicator": "no-such-slug"})
        self.assertContains(response, "No past releases match")

    def test_empty_upcoming_state_points_to_all_tab(self) -> None:
        Event.objects.all().delete()
        response = self.client.get("/")
        self.assertContains(response, "No upcoming releases")
        self.assertContains(response, "try the")  # hint to the All tab

    def test_empty_all_tab_state_does_not_point_at_itself(self) -> None:
        Event.objects.all().delete()
        response = self.client.get("/", {"tab": "all"})
        self.assertContains(response, "No releases on the calendar yet")
        self.assertNotContains(response, "No all releases")
        self.assertNotContains(response, "try the")


class MonthViewTests(TestCase):
    def setUp(self) -> None:
        self.cpi = Indicator.objects.create(
            name="Consumer Price Index (YoY)",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.YOY,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Monthly Consumer Price Index Indicator",
        )
        # 00:30 Sydney on the 19th is 13:30 UTC on the 18th (AEDT, UTC+11):
        # the event must still land on the 19th in the grid.
        self.boundary_event = Event.objects.create(
            indicator=self.cpi,
            reference_period=date(2026, 10, 1),
            release_at=sydney_datetime(2026, 11, 19, 0, 30),
            consensus=Decimal("3.000"),
        )
        self.mid_month_event = Event.objects.create(
            indicator=self.cpi,
            reference_period=date(2026, 9, 1),
            release_at=sydney_datetime(2026, 11, 17, 11, 30),
            actual=Decimal("3.100"),
            consensus=Decimal("3.000"),
            previous=Decimal("3.200"),
        )
        # RBA-style 2:30 PM release: must carry a PM marker in the grid,
        # or it reads as 2:30 AM (BugBot regression test).
        self.afternoon_event = Event.objects.create(
            indicator=self.cpi,
            reference_period=date(2026, 8, 1),
            release_at=sydney_datetime(2026, 11, 24, 14, 30),
            consensus=Decimal("3.900"),
        )

    def _get(self, **params):
        return self.client.get("/calendar/", params)

    def test_events_grouped_on_sydney_calendar_day(self) -> None:
        response = self._get(year=2026, month=11)
        by_day = response.context["events_by_day"]
        self.assertIn(19, by_day)
        self.assertIn(self.boundary_event.pk, [e.pk for e in by_day[19]])
        self.assertNotIn(18, by_day)

    def test_month_page_renders_values_inline(self) -> None:
        response = self._get(year=2026, month=11)
        self.assertContains(response, "November 2026")
        self.assertContains(response, "11:30 AM")  # Sydney time, with marker
        self.assertContains(response, "2:30 PM")  # afternoon not read as AM
        # Chip values are unitless; the unit shows once per chip (v-unit).
        self.assertContains(response, "3.1")  # actual
        self.assertContains(response, "3.2")  # previous
        self.assertContains(response, "v-unit")

    def test_full_page_vs_htmx_partial(self) -> None:
        full = self._get(year=2026, month=11)
        self.assertContains(full, 'class="site-nav"')
        self.assertContains(full, 'id="month-grid"')

        partial = self.client.get("/calendar/", {"year": 2026, "month": 11}, HTTP_HX_REQUEST="true")
        self.assertEqual(partial.status_code, 200)
        self.assertNotContains(partial, 'class="site-nav"')
        self.assertContains(partial, 'id="month-grid"')

    def test_prev_and_next_month_links(self) -> None:
        response = self._get(year=2026, month=11)
        self.assertContains(response, "?year=2026&amp;month=10")
        self.assertContains(response, "?year=2026&amp;month=12")

    def test_invalid_params_return_404(self) -> None:
        self.assertEqual(self._get(year=2026, month=13).status_code, 404)
        self.assertEqual(self._get(year="abc").status_code, 404)
        self.assertEqual(self._get(year=1899, month=6).status_code, 404)

    def test_defaults_to_current_sydney_month(self) -> None:
        response = self._get()
        now = timezone.localtime()
        self.assertEqual(response.context["year"], now.year)
        self.assertEqual(response.context["month"], now.month)


class AboutViewTests(TestCase):
    def test_about_page_renders(self) -> None:
        response = self.client.get("/about/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Browse the calendar")
        self.assertContains(response, "No paywall, ever")


class FmtValueFilterTests(TestCase):
    def test_none_becomes_em_dash(self) -> None:
        self.assertEqual(fmt_value(None, "%"), "—")

    def test_trailing_zeros_stripped(self) -> None:
        self.assertEqual(fmt_value(Decimal("4.200"), "%"), "4.2%")

    def test_keeps_significant_decimals(self) -> None:
        self.assertEqual(fmt_value(Decimal("0.050")), "0.05")
        self.assertEqual(fmt_value(Decimal("3.000"), "%"), "3%")

    def test_negative_keeps_sign(self) -> None:
        self.assertEqual(fmt_value(Decimal("-0.100"), "%"), "-0.1%")

    def test_percent_units_glue(self) -> None:
        self.assertEqual(fmt_value(Decimal("0.300"), "pp"), "0.3pp")

    def test_wordy_units_get_a_space(self) -> None:
        self.assertEqual(fmt_value(Decimal("3500.000"), "AUD m"), "3500 AUD m")
        self.assertEqual(fmt_value(Decimal("51.000"), "index"), "51 index")


class EventAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="test-pass-123"
        )
        cls.indicator = Indicator.objects.create(
            name="Unemployment Rate",
            frequency=Indicator.Frequency.MONTHLY,
            measure=Indicator.Measure.LEVEL,
            unit="%",
            source=Indicator.Source.ABS,
            source_release="Labour Force, Australia",
        )

    def setUp(self) -> None:
        self.client.force_login(self.user)

    def test_changelist_pages_render(self) -> None:
        self.assertEqual(self.client.get("/admin/events/indicator/").status_code, 200)
        self.assertEqual(self.client.get("/admin/events/event/").status_code, 200)

    def test_add_pages_render(self) -> None:
        self.assertEqual(self.client.get("/admin/events/indicator/add/").status_code, 200)
        self.assertEqual(self.client.get("/admin/events/event/add/").status_code, 200)

    def test_previous_autofilled_from_last_actual(self) -> None:
        Event.objects.create(
            indicator=self.indicator,
            reference_period="2026-09-01",
            release_at=timezone.now() - timedelta(days=30),
            actual=Decimal("4.100"),
        )
        response = self.client.post(
            "/admin/events/event/add/",
            {
                "indicator": str(self.indicator.pk),
                "reference_period": "2026-10-01",
                "release_at_0": "2026-11-19",
                "release_at_1": "11:30:00",
                "actual": "4.3",
                "previous": "",
                "consensus": "4.2",
                "source_url": "",
                "notes": "",
                "save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get(indicator=self.indicator, reference_period="2026-10-01")
        self.assertEqual(event.previous, Decimal("4.100"))

    def test_typed_previous_wins(self) -> None:
        Event.objects.create(
            indicator=self.indicator,
            reference_period="2026-09-01",
            release_at=timezone.now() - timedelta(days=30),
            actual=Decimal("4.100"),
        )
        response = self.client.post(
            "/admin/events/event/add/",
            {
                "indicator": str(self.indicator.pk),
                "reference_period": "2026-10-01",
                "release_at_0": "2026-11-19",
                "release_at_1": "11:30:00",
                "actual": "4.3",
                "previous": "4.150",  # source published a revision
                "consensus": "4.2",
                "source_url": "",
                "notes": "",
                "save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get(indicator=self.indicator, reference_period="2026-10-01")
        self.assertEqual(event.previous, Decimal("4.150"))

    def test_previous_autofill_excludes_self_when_period_moved_forward(self) -> None:
        # Regression (Cursor BugBot): editing an event and moving its reference
        # period to a later date while `previous` is blank must not copy the
        # event's own actual into previous — the DB row still carries the old,
        # earlier date and would otherwise match the autofill query.
        event = Event.objects.create(
            indicator=self.indicator,
            reference_period="2026-09-01",
            release_at=timezone.now() - timedelta(days=30),
            actual=Decimal("4.100"),
            previous=Decimal("4.000"),
        )
        response = self.client.post(
            f"/admin/events/event/{event.pk}/change/",
            {
                "indicator": str(self.indicator.pk),
                "reference_period": "2026-10-01",
                "release_at_0": "2026-11-19",
                "release_at_1": "11:30:00",
                "actual": "4.1",
                "previous": "",
                "consensus": "",
                "source_url": "",
                "notes": "",
                "save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertIsNone(event.previous)


class CollectionAdminTests(CollectionTestCase):
    """The collector's records in the admin: visible, and never editable."""

    url = "/admin/events/event/"

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="test-pass-123"
        )
        cls.unemployment_event = cls.schedule(cls.unemployment, consensus=Decimal("4.5"))
        cls.participation_event = cls.schedule(cls.participation, consensus=Decimal("64.2"))

    def setUp(self) -> None:
        self.client.force_login(self.user)

    def event_page(self, event: Event | None = None):
        return self.client.get(f"{self.url}{(event or self.unemployment_event).pk}/change/")

    def exhaust(self, event: Event) -> None:
        record_failure(
            [event],
            source_url=RELEASE_URL,
            parser_version=PARSER,
            error="HTTP 503 from the publisher",
            next_attempt_at=None,
        )

    def test_audit_changelists_render(self) -> None:
        self.collect_one()
        for url in ("/admin/events/fetchattempt/", "/admin/events/resultrevision/"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                # No way in to add, and no bulk delete on offer.
                self.assertNotContains(response, f"{url}add/")
                self.assertNotContains(response, "delete_selected")

    def test_audit_rows_cannot_be_added_edited_or_deleted(self) -> None:
        attempt = self.collect_one()
        for base, pk in (
            ("/admin/events/fetchattempt/", attempt.pk),
            ("/admin/events/resultrevision/", attempt.revisions.get().pk),
        ):
            with self.subTest(model=base):
                self.assertEqual(self.client.get(f"{base}add/").status_code, 403)
                self.assertEqual(self.client.get(f"{base}{pk}/change/").status_code, 200)
                self.assertEqual(
                    self.client.post(f"{base}{pk}/change/", {"error": "x"}).status_code, 403
                )
                self.assertEqual(self.client.get(f"{base}{pk}/delete/").status_code, 403)
                self.assertEqual(self.client.post(f"{base}{pk}/delete/").status_code, 403)

    def test_attempt_page_is_read_only_and_shows_the_evidence(self) -> None:
        attempt = self.collect_one()
        response = self.client.get(f"/admin/events/fetchattempt/{attempt.pk}/change/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, RELEASE_URL)
        self.assertContains(response, PARSER)
        self.assertContains(response, "Unemployment Rate")
        # The change it made, old → new.
        self.assertContains(response, "4.900")
        self.assertNotContains(response, 'name="error"')  # no field is an input
        self.assertNotContains(response, 'name="_save"')

    def test_event_page_shows_the_whole_collection_history(self) -> None:
        with clock():
            collect([PublisherResult(self.unemployment, OCTOBER, actual=Decimal("4.9"))])
            self.exhaust(self.unemployment_event)
        response = self.event_page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Collection state")
        self.assertContains(response, "Retries exhausted")
        self.assertContains(response, "HTTP 503 from the publisher")
        self.assertContains(response, RELEASE_URL)
        self.assertContains(response, "actual: — → 4.9")  # the attempt's "Changed" column
        self.assertContains(response, 'id="fetch_attempts-group"')

    def test_event_without_collection_history_shows_no_audit_sections(self) -> None:
        # (The sidebar always links to the "Fetch attempts" changelist, so look
        # for the inline groups themselves.)
        response = self.event_page(self.unemployment_event)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="collection_state-group"')
        self.assertNotContains(response, 'id="fetch_attempts-group"')
        self.assertNotContains(self.client.get(f"{self.url}add/"), 'id="fetch_attempts-group"')

    def test_saving_an_event_leaves_its_audit_rows_alone(self) -> None:
        self.collect_one()
        response = self.client.post(
            f"{self.url}{self.unemployment_event.pk}/change/",
            {
                "indicator": str(self.unemployment.pk),
                "reference_period": "2026-10-01",
                "release_at_0": "2026-11-19",
                "release_at_1": "11:30:00",
                "actual": "4.9",
                "previous": "",
                "consensus": "4.5",
                "source_url": RELEASE_URL,
                "notes": "edited by hand",
                "save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.unemployment_event.refresh_from_db()
        self.assertEqual(self.unemployment_event.notes, "edited by hand")
        self.assertEqual(FetchAttempt.objects.count(), 1)
        self.assertEqual(ResultRevision.objects.count(), 1)

    def test_event_changelist_shows_and_filters_collection_status(self) -> None:
        self.collect_one()
        self.exhaust(self.participation_event)
        response = self.client.get(self.url)
        self.assertContains(response, '<td class="field-collection_status">Collected</td>')
        self.assertContains(response, '<td class="field-collection_status">Retries exhausted</td>')
        self.assertContains(response, "?collection_state__status__exact=exhausted")
        exhausted = self.client.get(self.url, {"collection_state__status__exact": "exhausted"})
        self.assertEqual(list(exhausted.context["cl"].queryset), [self.participation_event])
        collected = self.client.get(self.url, {"collection_state__status__exact": "collected"})
        self.assertEqual(list(collected.context["cl"].queryset), [self.unemployment_event])

    def test_event_changelist_shows_a_dash_when_never_collected(self) -> None:
        response = self.client.get(self.url)
        self.assertContains(response, '<td class="field-collection_status">—</td>')
