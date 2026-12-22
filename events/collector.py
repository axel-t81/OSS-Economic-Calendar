"""Publisher-independent result collection, scheduling and reconciliation.

Adapters are registered explicitly for exact indicators within a source release.
The engine groups events by source release publication time, so every adapter
call represents one publisher release and its rows can be validated and written
atomically — including a release that publishes several reference periods.
"""

from __future__ import annotations

import fcntl
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from .models import CollectionState, CollectorState, Event, Indicator
from .services import (
    CollectionError,
    EventChange,
    PublisherResult,
    record_failure,
    record_results,
)

logger = logging.getLogger(__name__)

FIRST_ATTEMPT_DELAY = timedelta(minutes=2)
RETRY_DELAYS = tuple(timedelta(minutes=minutes) for minutes in (4, 8, 15, 30, 60))
RUN_INTERVAL_SECONDS = 60
RECONCILIATION_RETRY_DELAY = timedelta(minutes=15)
RECONCILIATION_MAX_FAILURES = 3
_url_is_web = URLValidator(schemes=["http", "https"])
_url_in_text = re.compile(r"https?://[^\s]+")


class CollectionFetchError(Exception):
    """An expected adapter failure whose message is safe to persist and log."""


class ResultAdapter(Protocol):
    """The boundary implemented by publisher integrations, never by the scheduler."""

    source_url: str
    parser_version: str

    def collect(self, events: Sequence[Event]) -> SourceResult:
        """Read the one source release containing every event in ``events``."""


@dataclass(frozen=True)
class SourceResult:
    """One source release's complete rows and shared provenance."""

    results: Sequence[PublisherResult]
    source_url: str
    retrieved_at: datetime
    parser_version: str
    notes: str = ""

    def __post_init__(self) -> None:
        # Materialize once so coverage validation cannot consume a generator
        # before record_results sees an empty release.
        object.__setattr__(self, "results", tuple(self.results))


@dataclass(frozen=True)
class Registration:
    source: str
    source_release: str
    indicator_names: frozenset[str]
    adapter: ResultAdapter


class AdapterRegistry:
    """Explicit automation support; absence from the registry means manual-only."""

    def __init__(self) -> None:
        self._registrations: dict[tuple[str, str], Registration] = {}

    def register(
        self,
        *,
        source: str,
        source_release: str,
        indicators: Iterable[str],
        adapter: ResultAdapter,
    ) -> Registration:
        key = (source, source_release)
        if key in self._registrations:
            raise ValueError(f"duplicate collector registration for {source}/{source_release}")
        names = frozenset(indicators)
        if not names or any(not name.strip() for name in names):
            raise ValueError("a collector registration needs exact indicator names")
        try:
            _url_is_web(adapter.source_url)
        except (ValidationError, AttributeError) as exc:
            raise ValueError("adapter.source_url must be a valid http(s) URL") from exc
        if not isinstance(adapter.parser_version, str) or not adapter.parser_version.strip():
            raise ValueError("adapter.parser_version is required")
        registration = Registration(source, source_release, names, adapter)
        self._registrations[key] = registration
        return registration

    def for_event(self, event: Event) -> Registration | None:
        registration = self._registrations.get(
            (event.indicator.source, event.indicator.source_release)
        )
        if registration is None or event.indicator.name not in registration.indicator_names:
            return None
        return registration


adapter_registry = AdapterRegistry()


@dataclass(frozen=True)
class ReleaseResult:
    registration: Registration
    events: tuple[Event, ...]
    changes: tuple[EventChange, ...] = ()
    error: str | None = None
    exhausted_events: tuple[Event, ...] = ()

    @property
    def failed(self) -> bool:
        return self.error is not None


@dataclass(frozen=True)
class RunReport:
    mode: str
    releases: tuple[ReleaseResult, ...]
    reconciliation_recorded: bool = False

    @property
    def event_count(self) -> int:
        return sum(len(release.events) for release in self.releases)

    @property
    def failed_count(self) -> int:
        return sum(release.failed for release in self.releases)

    @property
    def succeeded_count(self) -> int:
        return len(self.releases) - self.failed_count

    @property
    def updated_count(self) -> int:
        return sum(
            change.outcome == "updated" for release in self.releases for change in release.changes
        )

    @property
    def unchanged_count(self) -> int:
        return sum(
            change.outcome == "unchanged" for release in self.releases for change in release.changes
        )


@dataclass
class _Work:
    registration: Registration
    events: list[Event]


class Collector:
    """Select registered work and apply each publisher release independently."""

    def __init__(
        self,
        registry: AdapterRegistry = adapter_registry,
        *,
        retry_delays: Sequence[timedelta] = RETRY_DELAYS,
        reconciliation_days: int | None = None,
    ) -> None:
        self.registry = registry
        self.retry_delays = tuple(retry_delays)
        if not self.retry_delays or any(delay <= timedelta(0) for delay in self.retry_delays):
            raise ValueError("retry_delays must contain positive delays")
        self.reconciliation_days = (
            reconciliation_days
            if reconciliation_days is not None
            else settings.COLLECTOR_RECONCILIATION_DAYS
        )
        if self.reconciliation_days <= 0:
            raise ValueError("reconciliation_days must be positive")

    def eligible_events(
        self,
        *,
        reconcile: bool = False,
        force: bool = False,
        now: datetime | None = None,
        event_id: int | None = None,
        indicator: str | None = None,
    ) -> list[Event]:
        """Return registered events in deterministic order, never unsupported ones."""
        now = _aware(now or timezone.now())
        if event_id is not None and indicator is not None:
            raise ValueError("event_id and indicator filters are mutually exclusive")
        if force and event_id is None and indicator is None:
            raise ValueError("force requires an event_id or indicator filter")
        queryset = Event.objects.select_related("indicator", "collection_state").filter(
            indicator__is_active=True, release_at__lte=now - FIRST_ATTEMPT_DELAY
        )
        if event_id is not None:
            queryset = queryset.filter(pk=event_id)
        if indicator is not None:
            queryset = queryset.filter(Q(indicator__slug=indicator) | Q(indicator__name=indicator))
        # A narrow forced refresh ignores retry state and the revision window.
        if not force:
            if reconcile:
                queryset = queryset.filter(
                    Q(actual__isnull=True)
                    | Q(release_at__gte=now - timedelta(days=self.reconciliation_days))
                )
            else:
                queryset = queryset.filter(
                    Q(collection_state__isnull=True)
                    | Q(
                        collection_state__status=CollectionState.Status.RETRYING,
                        collection_state__next_attempt_at__lte=now,
                    )
                )
        # Newest first so a fresh release is processed before old catch-up work.
        events = queryset.order_by("-release_at", "indicator__name", "pk")
        return [event for event in events if self.registry.for_event(event) is not None]

    def run(
        self,
        *,
        reconcile: bool = False,
        force: bool = False,
        now: datetime | None = None,
        event_id: int | None = None,
        indicator: str | None = None,
        dry_run: bool = False,
    ) -> RunReport:
        now = _aware(now or timezone.now())
        full_reconciliation = (
            reconcile and event_id is None and indicator is None and not force and not dry_run
        )
        if full_reconciliation:
            state, _created = CollectorState.objects.get_or_create(pk=1)
            attempted_today = (
                state.last_reconciliation_attempt_at is not None
                and timezone.localtime(state.last_reconciliation_attempt_at).date()
                == timezone.localtime(now).date()
            )
            state.last_reconciliation_attempt_at = now
            if not attempted_today:
                state.reconciliation_failure_count = 0
            state.save(
                update_fields=["last_reconciliation_attempt_at", "reconciliation_failure_count"]
            )
        events = self.eligible_events(
            reconcile=reconcile,
            force=force,
            now=now,
            event_id=event_id,
            indicator=indicator,
        )
        results = tuple(
            self._run_release(work, dry_run=dry_run, force=force) for work in self._work(events)
        )
        if full_reconciliation and any(release.failed for release in results):
            state = CollectorState.objects.get(pk=1)
            state.reconciliation_failure_count += 1
            state.save(update_fields=["reconciliation_failure_count"])
        reconciliation_recorded = full_reconciliation and not any(
            release.failed for release in results
        )
        if reconciliation_recorded:
            state = CollectorState.objects.get(pk=1)
            state.last_reconciliation_at = timezone.now()
            state.last_reconciliation_for_date = timezone.localtime(
                state.last_reconciliation_attempt_at
            ).date()
            state.reconciliation_failure_count = 0
            state.save(
                update_fields=[
                    "last_reconciliation_at",
                    "last_reconciliation_for_date",
                    "reconciliation_failure_count",
                ]
            )
        return RunReport(
            "force" if force else "reconcile" if reconcile else "due",
            results,
            reconciliation_recorded=reconciliation_recorded,
        )

    def _work(self, events: Sequence[Event]) -> list[_Work]:
        grouped: dict[tuple[str, str, datetime], _Work] = {}
        for event in events:
            registration = self.registry.for_event(event)
            if registration is None:
                continue
            # One publication instant is one source release. Reference periods
            # may differ within it (for example monthly and quarterly CPI).
            key = (
                registration.source,
                registration.source_release,
                event.release_at,
            )
            grouped.setdefault(key, _Work(registration, [])).events.append(event)
        return list(grouped.values())

    def _run_release(self, work: _Work, *, dry_run: bool, force: bool = False) -> ReleaseResult:
        events = tuple(work.events)
        adapter = work.registration.adapter
        try:
            source = adapter.collect(events)
            _check_coverage(source, events)
            report = record_results(
                source.results,
                source_url=source.source_url,
                retrieved_at=source.retrieved_at,
                parser_version=source.parser_version,
                notes=source.notes,
                dry_run=dry_run,
            )
            return ReleaseResult(work.registration, events, changes=report.changes)
        except DatabaseError:
            # A database contention/error is not a publisher failure and must not
            # consume the release's bounded retry budget.
            raise
        except Exception as exc:
            return self._failed_release(work, exc, dry_run=dry_run, force=force)

    def _failed_release(
        self, work: _Work, exc: Exception, *, dry_run: bool, force: bool = False
    ) -> ReleaseResult:
        diagnostic = _diagnostic(exc)
        events = tuple(work.events)
        states = {
            state.event_id: state
            for state in CollectionState.objects.filter(event_id__in=[event.pk for event in events])
        }
        preserve_status_for = {
            event.pk
            for event in events
            if force
            and event.pk in states
            and states[event.pk].status == CollectionState.Status.COLLECTED
        }
        attempt_counts = {
            event.pk: (
                states[event.pk].attempt_count
                if event.pk in preserve_status_for
                else (states[event.pk].attempt_count if event.pk in states else 0) + 1
            )
            for event in events
        }
        logger.warning(
            "Result collection failed: source=%s release=%s parser=%s "
            "events=%s attempts=%s error=%s",
            work.registration.source,
            work.registration.source_release,
            work.registration.adapter.parser_version,
            ",".join(str(event.pk) for event in events),
            ",".join(f"{event_pk}:{count}" for event_pk, count in attempt_counts.items()),
            diagnostic,
        )
        exhausted_events = ()
        if not dry_run:
            delays = {}
            newly_exhausted = []
            for event in events:
                failed_before = states[event.pk].attempt_count if event.pk in states else 0
                delays[event.pk] = (
                    self.retry_delays[failed_before]
                    if failed_before < len(self.retry_delays)
                    else None
                )
                if failed_before == len(self.retry_delays) and event.pk not in preserve_status_for:
                    newly_exhausted.append(event)
            try:
                record_failure(
                    events,
                    source_url=work.registration.adapter.source_url,
                    parser_version=work.registration.adapter.parser_version,
                    error=diagnostic,
                    next_attempt_delays=delays,
                    preserve_status_for=preserve_status_for,
                )
                exhausted_events = tuple(newly_exhausted)
            except Exception as bookkeeping_error:
                # Keep independent releases isolated without exposing database
                # internals, tracebacks or adapter payloads in logs.
                logger.error(
                    "Could not record collector failure for release=%s (%s)",
                    work.registration.source_release,
                    type(bookkeeping_error).__name__,
                )
        return ReleaseResult(
            work.registration, events, error=diagnostic, exhausted_events=exhausted_events
        )


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or not timezone.is_aware(value):
        raise ValueError("collector time must be a timezone-aware datetime")
    return value


def _result_key(result: PublisherResult) -> tuple[str, date] | None:
    if isinstance(result.indicator, str):
        name = result.indicator
    elif isinstance(result.indicator, Indicator):
        name = result.indicator.name
    else:
        return None
    if not isinstance(result.reference_period, date) or isinstance(
        result.reference_period, datetime
    ):
        return None
    return name, result.reference_period


def _check_coverage(source: SourceResult, events: Sequence[Event]) -> None:
    """Reject a partial/misrouted page before record_results can write any row."""
    if not isinstance(source, SourceResult):
        raise CollectionError(["adapter must return a SourceResult"])
    expected = {(event.indicator.name, event.reference_period) for event in events}
    seen: set[tuple[str, date]] = set()
    problems = []
    for number, result in enumerate(source.results, start=1):
        if not isinstance(result, PublisherResult):
            problems.append(f"result {number}: must be a PublisherResult")
            continue
        key = _result_key(result)
        if key is None:
            # record_results supplies the detailed type/period validation.
            continue
        if key not in expected:
            problems.append(f"result {number}: {key[0]} · {key[1]} was not requested")
        elif key in seen:
            problems.append(f"result {number}: duplicate of {key[0]} · {key[1]}")
        seen.add(key)
    missing = expected - seen
    if missing:
        problems.extend(f"missing result for {name} · {period}" for name, period in sorted(missing))
    if problems:
        raise CollectionError(problems)


def _redact_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return "[redacted URL]"


def _diagnostic(exc: Exception) -> str:
    if isinstance(exc, CollectionError):
        text = "; ".join(exc.problems)
    elif isinstance(exc, CollectionFetchError):
        text = str(exc)
    else:
        # Arbitrary exceptions can contain response bodies, credentials or SQL.
        text = f"unexpected {type(exc).__name__} from adapter"
    text = " ".join(text.split())
    text = _url_in_text.sub(_redact_url, text)
    if not text:
        # record_failure rejects a blank error; without a fallback the retry
        # transition would be lost and the event would be retried every tick.
        text = f"adapter failed without details ({type(exc).__name__})"
    return text[:1000]


def reconciliation_due(now: datetime) -> bool:
    """Whether the full Sydney-day reconciliation should run at ``now``."""
    now = _aware(now)
    local_now = timezone.localtime(now)
    try:
        scheduled = datetime.strptime(settings.COLLECTOR_RECONCILIATION_TIME, "%H:%M").time()
    except ValueError as exc:
        raise ValueError("COLLECTOR_RECONCILIATION_TIME must use HH:MM") from exc
    if (local_now.hour, local_now.minute) < (scheduled.hour, scheduled.minute):
        return False
    state = CollectorState.objects.filter(pk=1).first()
    if state is None:
        return True
    completed_for_date = state.last_reconciliation_for_date
    if completed_for_date is None and state.last_reconciliation_at is not None:
        # Backward compatibility for state recorded before the explicit Sydney
        # coverage date existed. New writes set it only after a successful sweep.
        completed_for_date = timezone.localtime(state.last_reconciliation_at).date()
    if completed_for_date == local_now.date():
        return False
    if state.last_reconciliation_attempt_at is not None:
        attempted_today = (
            timezone.localtime(state.last_reconciliation_attempt_at).date() == local_now.date()
        )
        if attempted_today and state.reconciliation_failure_count >= RECONCILIATION_MAX_FAILURES:
            return False
        if (
            attempted_today
            and now - state.last_reconciliation_attempt_at < RECONCILIATION_RETRY_DELAY
        ):
            return False
    return True


class CollectorLock:
    """A non-blocking, OS-released lock for one machine and its SQLite volume."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or settings.COLLECTOR_LOCK_PATH)
        self._handle = None

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._handle.close()
            self._handle = None
            return False
        return True

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._handle is not None:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None


class RunnerLock(CollectorLock):
    """Prevent duplicate foreground runners without blocking one-shot diagnostics."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            collection_path = Path(settings.COLLECTOR_LOCK_PATH)
            path = collection_path.with_name(
                f"{collection_path.stem}.runner{collection_path.suffix}"
            )
        super().__init__(path)
