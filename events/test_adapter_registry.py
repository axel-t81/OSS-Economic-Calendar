"""Integration checks for the production publisher allow-list and due queue."""

from datetime import date, timedelta

from django.core import management
from django.test import TestCase
from django.utils import timezone

from .adapters.abs import EXCLUDED_INDICATORS as ABS_EXCLUDED
from .adapters.abs import SUPPORTED_INDICATORS as ABS_SUPPORTED
from .adapters.ai_group import EXCLUDED_INDICATORS as AI_GROUP_EXCLUDED
from .adapters.ai_group import SUPPORTED_INDICATORS as AI_GROUP_SUPPORTED
from .adapters.anz import EXCLUDED_INDICATORS as ANZ_EXCLUDED
from .adapters.anz import SUPPORTED_INDICATORS as ANZ_SUPPORTED
from .adapters.cotality import EXCLUDED_INDICATORS as COTALITY_EXCLUDED
from .adapters.cotality import SUPPORTED_INDICATORS as COTALITY_SUPPORTED
from .adapters.nab import EXCLUDED_INDICATORS as NAB_EXCLUDED
from .adapters.nab import SUPPORTED_INDICATORS as NAB_SUPPORTED
from .adapters.rba import SUPPORTED_INDICATORS as RBA_SUPPORTED
from .adapters.sp_global import EXCLUDED_INDICATORS as SP_GLOBAL_EXCLUDED
from .adapters.sp_global import SUPPORTED_INDICATORS as SP_GLOBAL_SUPPORTED
from .adapters.westpac import EXCLUDED_INDICATORS as WESTPAC_EXCLUDED
from .adapters.westpac import SUPPORTED_INDICATORS as WESTPAC_SUPPORTED
from .collector import Collector, adapter_registry
from .models import Event, FetchAttempt, Indicator


class ProductionAdapterRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        management.call_command("seed_indicators", verbosity=0)

    def test_registry_exactly_matches_the_published_support_matrix(self) -> None:
        expected = (
            {
                (Indicator.Source.ABS, release, name)
                for release, names in ABS_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.RBA, release, name)
                for release, names in RBA_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.WESTPAC_MI, release, name)
                for release, names in WESTPAC_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.ANZ, release, name)
                for release, names in ANZ_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.AI_GROUP, release, name)
                for release, names in AI_GROUP_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.NAB, release, name)
                for release, names in NAB_SUPPORTED.items()
                for name in names
            }
            | {
                (Indicator.Source.COTALITY, release, name)
                for release, names in COTALITY_SUPPORTED.items()
                for name in names
            }
        )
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

    def test_every_cal22_catalogue_indicator_is_explicitly_supported_or_excluded(self) -> None:
        cases = (
            (Indicator.Source.WESTPAC_MI, WESTPAC_SUPPORTED, WESTPAC_EXCLUDED),
            (Indicator.Source.ANZ, ANZ_SUPPORTED, ANZ_EXCLUDED),
            (Indicator.Source.AI_GROUP, AI_GROUP_SUPPORTED, AI_GROUP_EXCLUDED),
        )
        for source, support, exclusions in cases:
            with self.subTest(source=source):
                supported = {name for names in support.values() for name in names}
                excluded = {name for names in exclusions.values() for name in names}
                catalogue = set(
                    Indicator.objects.filter(source=source).values_list("name", flat=True)
                )
                self.assertFalse(supported & excluded)
                self.assertEqual(supported | excluded, catalogue)
                self.assertTrue(
                    all(reason for names in exclusions.values() for reason in names.values())
                )

    def test_every_cal23_catalogue_indicator_is_explicitly_supported_or_excluded(self) -> None:
        cases = (
            (Indicator.Source.NAB, NAB_SUPPORTED, NAB_EXCLUDED),
            (Indicator.Source.COTALITY, COTALITY_SUPPORTED, COTALITY_EXCLUDED),
        )
        for source, support, exclusions in cases:
            with self.subTest(source=source):
                supported = {name for names in support.values() for name in names}
                excluded = {name for names in exclusions.values() for name in names}
                catalogue = set(
                    Indicator.objects.filter(source=source).values_list("name", flat=True)
                )
                self.assertFalse(supported & excluded)
                self.assertEqual(supported | excluded, catalogue)
                self.assertTrue(
                    all(reason for names in exclusions.values() for reason in names.values())
                )

    def test_every_cal24_sp_global_indicator_is_explicitly_manual_only(self) -> None:
        supported = {name for names in SP_GLOBAL_SUPPORTED.values() for name in names}
        excluded = {name for names in SP_GLOBAL_EXCLUDED.values() for name in names}
        catalogue = list(Indicator.objects.filter(source=Indicator.Source.SP_GLOBAL))
        self.assertFalse(supported)
        self.assertFalse(supported & excluded)
        self.assertEqual(excluded, {indicator.name for indicator in catalogue})
        self.assertEqual(len(catalogue), 6)
        self.assertTrue(
            all(reason for names in SP_GLOBAL_EXCLUDED.values() for reason in names.values())
        )
        for indicator in catalogue:
            with self.subTest(indicator=indicator.name):
                candidate = Event(
                    indicator=indicator,
                    reference_period=self._period(indicator),
                    release_at=timezone.now(),
                )
                self.assertIsNone(adapter_registry.for_event(candidate))

    def test_cal24_released_events_never_enter_collection_or_receive_writes(self) -> None:
        now = timezone.now()
        events = [
            Event.objects.create(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=now - timedelta(days=1),
            )
            for indicator in Indicator.objects.filter(source=Indicator.Source.SP_GLOBAL)
        ]
        collector = Collector()
        self.assertFalse(collector.eligible_events(now=now))
        self.assertFalse(collector.eligible_events(now=now, reconcile=True))

        report = collector.run(now=now, reconcile=True)

        self.assertEqual(report.event_count, 0)
        self.assertEqual(FetchAttempt.objects.count(), 0)
        for event in events:
            event.refresh_from_db()
            self.assertIsNone(event.actual)
            self.assertIsNone(event.previous)

    def test_every_supported_event_enters_the_queue_at_plus_two_minutes(self) -> None:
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
