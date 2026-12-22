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
from .adapters.td_mi import EXCLUDED_INDICATORS as TD_MI_EXCLUDED
from .adapters.td_mi import SUPPORTED_INDICATORS as TD_MI_SUPPORTED
from .adapters.westpac import EXCLUDED_INDICATORS as WESTPAC_EXCLUDED
from .adapters.westpac import SUPPORTED_INDICATORS as WESTPAC_SUPPORTED
from .collector import Collector, adapter_registry
from .models import CollectionState, Event, FetchAttempt, Indicator

PUBLISHER_METADATA = (
    (Indicator.Source.ABS, ABS_SUPPORTED, ABS_EXCLUDED),
    (Indicator.Source.RBA, RBA_SUPPORTED, {}),
    (Indicator.Source.WESTPAC_MI, WESTPAC_SUPPORTED, WESTPAC_EXCLUDED),
    (Indicator.Source.ANZ, ANZ_SUPPORTED, ANZ_EXCLUDED),
    (Indicator.Source.AI_GROUP, AI_GROUP_SUPPORTED, AI_GROUP_EXCLUDED),
    (Indicator.Source.NAB, NAB_SUPPORTED, NAB_EXCLUDED),
    (Indicator.Source.COTALITY, COTALITY_SUPPORTED, COTALITY_EXCLUDED),
    (Indicator.Source.SP_GLOBAL, SP_GLOBAL_SUPPORTED, SP_GLOBAL_EXCLUDED),
    (Indicator.Source.TD_MI, TD_MI_SUPPORTED, TD_MI_EXCLUDED),
)


def _metadata_keys(source: str, metadata: dict) -> set[tuple[str, str, str]]:
    return {
        (source, source_release, name)
        for source_release, names in metadata.items()
        for name in names
    }


SUPPORTED_KEYS = {
    key
    for source, supported, _excluded in PUBLISHER_METADATA
    for key in _metadata_keys(source, supported)
}
EXCLUDED_KEYS = {
    key
    for source, _supported, excluded in PUBLISHER_METADATA
    for key in _metadata_keys(source, excluded)
}


class ProductionAdapterRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        management.call_command("seed_indicators", verbosity=0)

    def test_registry_exactly_matches_the_published_support_matrix(self) -> None:
        registered = set()
        for indicator in Indicator.objects.filter(is_active=True):
            candidate = Event(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=timezone.now(),
            )
            registration = adapter_registry.for_event(candidate)
            if registration is not None:
                registered.add((indicator.source, indicator.source_release, indicator.name))
        self.assertEqual(registered, SUPPORTED_KEYS)

    def test_every_active_catalogue_indicator_is_explicitly_supported_or_excluded(self) -> None:
        catalogue = list(Indicator.objects.filter(is_active=True))
        catalogue_keys = {
            (indicator.source, indicator.source_release, indicator.name) for indicator in catalogue
        }

        self.assertEqual(len(catalogue), 57)
        self.assertEqual(len(SUPPORTED_KEYS), 46)
        self.assertEqual(len(EXCLUDED_KEYS), 11)
        self.assertFalse(SUPPORTED_KEYS & EXCLUDED_KEYS)
        self.assertEqual(SUPPORTED_KEYS | EXCLUDED_KEYS, catalogue_keys)
        self.assertTrue(
            all(
                reason
                for _source, _supported, excluded in PUBLISHER_METADATA
                for names in excluded.values()
                for reason in names.values()
            )
        )

        for indicator in catalogue:
            key = (indicator.source, indicator.source_release, indicator.name)
            if key not in EXCLUDED_KEYS:
                continue
            with self.subTest(indicator=indicator.name):
                candidate = Event(
                    indicator=indicator,
                    reference_period=self._period(indicator),
                    release_at=timezone.now(),
                )
                self.assertIsNone(adapter_registry.for_event(candidate))

    def test_cal24_and_cal25_publishers_are_entirely_manual_only(self) -> None:
        cases = (
            (Indicator.Source.SP_GLOBAL, SP_GLOBAL_SUPPORTED, SP_GLOBAL_EXCLUDED, 6),
            (Indicator.Source.TD_MI, TD_MI_SUPPORTED, TD_MI_EXCLUDED, 1),
        )
        for source, supported, excluded, expected_count in cases:
            with self.subTest(source=source):
                catalogue = set(
                    Indicator.objects.filter(source=source, is_active=True).values_list(
                        "name", flat=True
                    )
                )
                self.assertFalse(supported)
                self.assertEqual(len(catalogue), expected_count)
                self.assertEqual({name for names in excluded.values() for name in names}, catalogue)

    def test_manual_only_events_never_enter_collection_or_receive_writes(self) -> None:
        now = timezone.now()
        manual_only = [
            indicator
            for indicator in Indicator.objects.filter(is_active=True)
            if (indicator.source, indicator.source_release, indicator.name) in EXCLUDED_KEYS
        ]
        events = [
            Event.objects.create(
                indicator=indicator,
                reference_period=self._period(indicator),
                release_at=now - timedelta(days=1),
            )
            for indicator in manual_only
        ]
        self.assertEqual(len(events), 11)
        original_updated_at = {event.pk: event.updated_at for event in events}
        collector = Collector()
        self.assertFalse(collector.eligible_events(now=now))
        self.assertFalse(collector.eligible_events(now=now, reconcile=True))
        self.assertFalse(collector.eligible_events(now=now, force=True, event_id=events[0].pk))

        report = collector.run(now=now, reconcile=True)

        self.assertEqual(report.event_count, 0)
        self.assertEqual(FetchAttempt.objects.count(), 0)
        self.assertEqual(CollectionState.objects.count(), 0)
        for event in events:
            event.refresh_from_db()
            self.assertIsNone(event.actual)
            self.assertIsNone(event.previous)
            self.assertEqual(event.updated_at, original_updated_at[event.pk])

    def test_every_supported_event_enters_the_queue_at_plus_two_minutes(self) -> None:
        now = timezone.now()
        released_at = now - timedelta(minutes=2)
        expected = set()
        for indicator in Indicator.objects.filter(is_active=True):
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
        self.assertEqual(len(expected), 46)

    @staticmethod
    def _period(indicator: Indicator) -> date:
        if indicator.frequency == Indicator.Frequency.QUARTERLY:
            return date(2026, 10, 1)
        return date(2026, 11, 1)
