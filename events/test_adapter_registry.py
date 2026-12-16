"""Integration checks for the production publisher allow-list and due queue."""

from datetime import date, timedelta

from django.core import management
from django.test import TestCase
from django.utils import timezone

from .adapters.abs import EXCLUDED_INDICATORS as ABS_EXCLUDED
from .adapters.abs import SUPPORTED_INDICATORS as ABS_SUPPORTED
from .adapters.rba import SUPPORTED_INDICATORS as RBA_SUPPORTED
from .collector import Collector, adapter_registry
from .models import Event, Indicator


class ProductionAdapterRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        management.call_command("seed_indicators", verbosity=0)

    def test_registry_exactly_matches_the_published_abs_rba_support_matrix(self) -> None:
        expected = {
            (Indicator.Source.ABS, release, name)
            for release, names in ABS_SUPPORTED.items()
            for name in names
        } | {
            (Indicator.Source.RBA, release, name)
            for release, names in RBA_SUPPORTED.items()
            for name in names
        }
        registered = set()
        for indicator in Indicator.objects.all():
            candidate = Event(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=timezone.now(),
            )
            registration = adapter_registry.for_event(candidate)
            if registration is not None:
                registered.add((indicator.source, indicator.source_release, indicator.name))
        self.assertEqual(registered, expected)

    def test_every_abs_catalogue_indicator_is_explicitly_supported_or_excluded(self) -> None:
        supported = {name for names in ABS_SUPPORTED.values() for name in names}
        excluded = {name for names in ABS_EXCLUDED.values() for name in names}
        catalogue = set(
            Indicator.objects.filter(source=Indicator.Source.ABS).values_list("name", flat=True)
        )
        self.assertFalse(supported & excluded)
        self.assertEqual(supported | excluded, catalogue)
        self.assertTrue(all(reason for names in ABS_EXCLUDED.values() for reason in names.values()))

    def test_every_supported_abs_rba_event_enters_the_queue_at_plus_two_minutes(self) -> None:
        now = timezone.now()
        released_at = now - timedelta(minutes=2)
        expected = set()
        for indicator in Indicator.objects.all():
            candidate = Event(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=released_at,
            )
            if adapter_registry.for_event(candidate) is None:
                continue
            event = Event.objects.create(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=released_at,
            )
            expected.add(event.pk)

        collector = Collector()
        early = collector.eligible_events(now=released_at + timedelta(seconds=119))
        due = collector.eligible_events(now=released_at + timedelta(seconds=120))
        self.assertFalse(early)
        self.assertEqual({event.pk for event in due}, expected)
        self.assertTrue(expected)

    @staticmethod
    def _period(indicator: Indicator) -> date:
        if indicator.frequency == Indicator.Frequency.QUARTERLY:
            return date(2026, 10, 1)
        return date(2026, 11, 1)
