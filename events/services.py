"""Application services: the single write path for release events.

Two callers share it. ``import_events`` loads committed CSV batches by hand, and
the automated result collector writes values read from a publisher's release.
Both go through :func:`upsert_event`, so they share one identity rule —
``(indicator, reference_period)`` — and one safety rule: a blank value never
clears a stored one.

Automated writes also go through :func:`record_results`, which checks a whole
source release before touching anything and then writes the values and their
audit trail (``FetchAttempt``, ``ResultRevision``, ``CollectionState``) in one
transaction, and :func:`record_failure`, which records why an attempt failed and
when to try again.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import connection, transaction
from django.utils import timezone

from .models import CollectionState, Event, FetchAttempt, Indicator, ResultRevision

# What a caller may set on an event through upsert_event(), and the subset an
# automated collection may set: the publisher's figures and the page they came
# from — never the forecast, the schedule or the hand-written notes.
WRITABLE_FIELDS = ("release_at", "actual", "previous", "consensus", "source_url", "notes")
RESULT_FIELDS = ResultRevision.Field.values
COLLECTED_FIELDS = (*RESULT_FIELDS, "source_url")
DECIMAL_FIELDS = ("actual", "previous", "consensus")

# The numeric fields all share one DecimalField shape. Read it from the model so
# the service can never drift from what the database can actually store.
_EVENT_DECIMAL_FIELD = Event._meta.get_field("actual")
DECIMAL_MAX_DIGITS = _EVENT_DECIMAL_FIELD.max_digits
DECIMAL_PLACES = _EVENT_DECIMAL_FIELD.decimal_places
_DECIMAL_QUANTUM = Decimal(1).scaleb(-DECIMAL_PLACES)
_DECIMAL_CONTEXT = _EVENT_DECIMAL_FIELD.context  # prec=max_digits, ROUND_HALF_EVEN

_url_is_web = URLValidator(schemes=["http", "https"])


class CollectionError(Exception):
    """A source release was not safe to apply, so nothing was written.

    ``problems`` lists every reason that was found, so one run surfaces them all.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__(
            "Nothing was recorded:\n" + "\n".join(f"  {problem}" for problem in self.problems)
        )


@dataclass(frozen=True)
class FieldChange:
    """One field a write sets; ``old`` is None when the event is being created."""

    field: str
    old: object
    new: object


@dataclass(frozen=True)
class EventChange:
    """What one upsert did — or, on a dry run, would do.

    ``event`` is the saved row, except on a dry run of a create, where it is an
    unsaved preview carrying the values the create would store.
    """

    event: Event
    created: bool
    changes: tuple[FieldChange, ...]

    @property
    def outcome(self) -> str:
        """ "created", "updated" or "unchanged"."""
        if self.created:
            return "created"
        return "updated" if self.changes else "unchanged"

    @property
    def label(self) -> str:
        return event_label(self.event.indicator, self.event.reference_period)


@dataclass(frozen=True)
class PublisherResult:
    """One indicator's figures as read from a publisher release.

    ``indicator`` is the catalogue row, or its exact name. ``actual`` and
    ``previous`` are the publisher's own numbers, None where the release does not
    publish one; ``evidence`` says where on the page they were read from.
    """

    indicator: Indicator | str
    reference_period: date
    actual: Decimal | None = None
    previous: Decimal | None = None
    evidence: str = ""


@dataclass(frozen=True)
class CollectionReport:
    """What :func:`record_results` did: one change per result, in the order given.

    ``attempts`` is empty on a dry run, which writes nothing at all.
    """

    changes: tuple[EventChange, ...]
    attempts: tuple[FetchAttempt, ...]


def event_label(indicator: Indicator, reference_period: date) -> str:
    """'Unemployment Rate · OCT 2026' for any indicator and reference period."""
    label = Event(indicator=indicator, reference_period=reference_period).reference_period_label
    return f"{indicator.name} · {label}"


def reference_period_problem(indicator: Indicator, reference_period: date) -> str | None:
    """Why a valid date is not aligned to the indicator's reporting period."""
    if reference_period.day != 1:
        return "reference_period must be the first day of the reference month"
    if indicator.frequency == Indicator.Frequency.QUARTERLY and reference_period.month not in (
        1,
        4,
        7,
        10,
    ):
        return "reference_period must start a quarter (Jan/Apr/Jul/Oct) for a quarterly indicator"
    return None


def parse_decimal(field: str, value: object) -> tuple[Decimal | None, str | None]:
    """(number, None) for a value the field can store, (None, error) otherwise.

    Blank is (None, None). Strings and floats go through ``str()`` so ``0.1`` is
    read as the decimal a person would see, not the float's binary expansion.
    The number is fitted to the field's precision the same way Django stores it
    (``ROUND_HALF_EVEN``), so a publisher's extra decimal places cannot cause a
    value to be rewritten on every collection; a value that still will not fit
    is refused before anything is written.
    """
    if value is None or value == "":
        return None, None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None, f"{field} must be a number"
    if not number.is_finite():
        return None, f"{field} must be a finite number"
    try:
        fitted = number.quantize(_DECIMAL_QUANTUM, context=_DECIMAL_CONTEXT)
    except InvalidOperation:
        return (
            None,
            f"{field} must fit the field "
            f"(at most {DECIMAL_MAX_DIGITS} digits, {DECIMAL_PLACES} decimal places)",
        )
    return fitted, None


def find_event(indicator: Indicator, reference_period: date) -> Event | None:
    """The event scheduled for ``(indicator, reference_period)``, if there is one."""
    return (
        Event.objects.select_related("indicator")
        .filter(indicator=indicator, reference_period=reference_period)
        .first()
    )


def _wanted(values: Mapping[str, object], allowed: Sequence[str]) -> dict[str, object]:
    """``values`` in ``allowed`` order, keeping only the fields that carry something.

    An empty string or None means "not supplied", never "clear" — dropping it
    here is what makes re-running with blanks harmless. Numeric fields are
    fitted to the stored precision (and refused if they cannot fit), so direct
    callers of :func:`upsert_event` get the same safety as the CSV and collector
    paths.
    """
    unknown = sorted(set(values) - set(allowed))
    if unknown:
        raise ValueError(f"field(s) not writable here: {', '.join(unknown)}")
    wanted = {
        field: values[field]
        for field in allowed
        if field in values and values[field] is not None and values[field] != ""
    }
    for field in DECIMAL_FIELDS:
        if field in wanted:
            number, error = parse_decimal(field, wanted[field])
            if error:
                raise ValueError(error)
            wanted[field] = number
    return wanted


def _diff(event: Event, wanted: Mapping[str, object]) -> tuple[FieldChange, ...]:
    """The fields in ``wanted`` whose value differs from what ``event`` stores."""
    return tuple(
        FieldChange(field, getattr(event, field), value)
        for field, value in wanted.items()
        if getattr(event, field) != value
    )


def apply_changes(event: Event, changes: Sequence[FieldChange]) -> None:
    """Set ``changes`` on ``event`` and save exactly those fields."""
    for change in changes:
        setattr(event, change.field, change.new)
    # auto_now only fires for the fields named here.
    event.save(update_fields=[*(change.field for change in changes), "updated_at"])


def upsert_event(
    indicator: Indicator,
    reference_period: date,
    values: Mapping[str, object],
    *,
    write: bool = True,
) -> EventChange:
    """Create or update ``(indicator, reference_period)`` from ``values``.

    ``values`` may name any of :data:`WRITABLE_FIELDS`; blank entries are skipped
    rather than stored, so a value can only be cleared in the admin. With
    ``write=False`` nothing is saved and the result describes what a real run
    would do.
    """
    wanted = _wanted(values, WRITABLE_FIELDS)
    event = find_event(indicator, reference_period)
    if event is None:
        changes = tuple(FieldChange(field, None, value) for field, value in wanted.items())
        if write:
            event = Event.objects.create(
                indicator=indicator, reference_period=reference_period, **wanted
            )
        else:
            event = Event(indicator=indicator, reference_period=reference_period, **wanted)
        return EventChange(event, True, changes)
    changes = _diff(event, wanted)
    if write and changes:
        apply_changes(event, changes)
    return EventChange(event, False, changes)


def format_value(field: str, value: object) -> str:
    """Command-line rendering of one event value."""
    if value is None:
        return "—"
    if field == "release_at":
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M")
    if isinstance(value, Decimal):
        # Stored decimals carry the field's trailing zeros ("4.700"); show the
        # value as written ("4.7") without changing how it compares.
        if not value:
            return "0"
        return format(value.normalize(), "f")
    return str(value)


def describe_changes(changes: Iterable[FieldChange]) -> str:
    """ "actual: — → 4.9, previous: 4.7 → 4.8" — the shared change report line."""
    return ", ".join(
        f"{change.field}: {format_value(change.field, change.old)} → "
        f"{format_value(change.field, change.new)}"
        for change in changes
    )


def _is_date(value: object) -> bool:
    """True for a ``date`` that is not a ``datetime``."""
    return isinstance(value, date) and not isinstance(value, datetime)


def _aware_datetime_problem(name: str, value: object) -> str | None:
    """Why ``value`` is not a usable aware datetime, or None when it is."""
    if not isinstance(value, datetime) or not timezone.is_aware(value):
        return f"{name} must be a timezone-aware datetime"
    return None


def _resolve_indicator(
    reference: object,
    number: int,
    by_name: Mapping[str, Indicator],
    by_pk: Mapping[int, Indicator],
) -> tuple[Indicator | None, str | None]:
    """Resolve a :class:`PublisherResult`'s indicator reference to a catalogue row."""
    if isinstance(reference, str):
        indicator = by_name.get(reference)
        if indicator is None:
            return None, f"result {number}: unknown indicator '{reference}'"
        return indicator, None
    if isinstance(reference, Indicator):
        if reference.pk is None:
            return None, f"result {number}: indicator '{reference.name}' is not saved"
        indicator = by_pk.get(reference.pk)
        if indicator is None:
            return None, f"result {number}: unknown indicator '{reference.name}'"
        return indicator, None
    return None, f"result {number}: indicator must be an Indicator or its exact name"


def _indicator_lookup(
    results: Sequence["PublisherResult"],
) -> tuple[dict[str, Indicator], dict[int, Indicator]]:
    """Fetch every indicator a release refers to, fresh from the database."""
    names = {result.indicator for result in results if isinstance(result.indicator, str)}
    pks = {
        result.indicator.pk
        for result in results
        if isinstance(result.indicator, Indicator) and result.indicator.pk is not None
    }
    return (
        Indicator.objects.in_bulk(names, field_name="name"),
        Indicator.objects.in_bulk(pks),
    )


def _load_events_for_write(event_pks: Sequence[int]) -> dict[int, Event]:
    """Load the events fresh inside the write transaction.

    Never diff or save an event loaded during validation: another writer (an
    admin edit, or a previous collector run) may have changed it since. On a
    backend with row locks, ``select_for_update`` holds the rows until commit.
    """
    queryset = Event.objects.select_related("indicator").filter(pk__in=event_pks)
    if connection.features.has_select_for_update:
        queryset = queryset.select_for_update()
    return {event.pk: event for event in queryset}


def _check_evidence(source_url: str, parser_version: str) -> list[str]:
    """Problems with the evidence that every recorded attempt has to carry."""
    problems = []
    if not isinstance(source_url, str) or not source_url.strip():
        problems.append("source_url is required: every automated value needs a publisher page")
    else:
        try:
            _url_is_web(source_url)
        except ValidationError:
            problems.append("source_url must be a valid http(s) URL")
    if not isinstance(parser_version, str) or not parser_version.strip():
        problems.append("parser_version is required")
    return problems


def _set_state(event: Event, **fields: object) -> CollectionState:
    """Rewrite the event's collection state with ``fields``, creating it on first use.

    Keyed by id rather than by the instance: creating the state *through* an
    instance makes Django cache that first copy on it, and the cached copy then
    goes stale after every later attempt.
    """
    state, created = CollectionState.objects.get_or_create(event_id=event.pk, defaults=fields)
    if not created:
        for name, value in fields.items():
            setattr(state, name, value)
        state.save()
    return state


def _record_success(
    event: Event,
    change: EventChange,
    *,
    attempted_at: datetime,
    source_url: str,
    retrieved_at: datetime,
    parser_version: str,
    notes: str,
) -> FetchAttempt:
    """Append the attempt, one revision per changed value, and refresh the state."""
    attempt = FetchAttempt.objects.create(
        event=event,
        attempted_at=attempted_at,
        outcome=FetchAttempt.Outcome.SUCCEEDED,
        source_url=source_url,
        retrieved_at=retrieved_at,
        parser_version=parser_version,
        notes=notes,
    )
    for field_change in change.changes:
        if field_change.field in RESULT_FIELDS:
            ResultRevision.objects.create(
                event=event,
                attempt=attempt,
                field=field_change.field,
                old_value=field_change.old,
                new_value=field_change.new,
            )
    _set_state(
        event,
        status=CollectionState.Status.COLLECTED,
        attempt_count=0,
        next_attempt_at=None,
        last_attempt_at=attempted_at,
        last_success_at=attempted_at,
        retrieved_at=retrieved_at,
        source_url=source_url,
        parser_version=parser_version,
        last_error="",
    )
    return attempt


def record_results(
    results: Iterable[PublisherResult],
    *,
    source_url: str,
    retrieved_at: datetime,
    parser_version: str,
    notes: str = "",
    dry_run: bool = False,
) -> CollectionReport:
    """Write one publisher release — every result and its audit trail, or nothing.

    The whole release is checked first: the evidence, each value, duplicates,
    and that a scheduled event exists for every result. Every problem is
    collected before raising :class:`CollectionError`, and nothing is written
    unless the release is clean. Only ``actual``, ``previous`` and ``source_url``
    are ever set; the forecast, the schedule and the notes are left exactly as
    they were, and no event is ever created here. With ``dry_run`` nothing is
    written at all.

    Events are re-read inside the write transaction and diffed against that
    fresh copy, so a concurrent edit cannot leave a stale value or revision.
    """
    results = list(results) if results is not None else []
    if not results:
        raise CollectionError(["no results to record"])
    problems = _check_evidence(source_url, parser_version)
    timestamp_problem = _aware_datetime_problem("retrieved_at", retrieved_at)
    if timestamp_problem:
        problems.append(timestamp_problem)

    indicators_by_name, indicators_by_pk = _indicator_lookup(results)
    prepared = []
    first_seen: dict[tuple[int, date], int] = {}
    for number, result in enumerate(results, start=1):
        if not _is_date(result.reference_period):
            # A string or a datetime here would either crash or be silently
            # truncated; say so instead.
            problems.append(f"result {number}: reference_period must be a date")
            continue
        indicator, indicator_problem = _resolve_indicator(
            result.indicator, number, indicators_by_name, indicators_by_pk
        )
        if indicator_problem:
            problems.append(indicator_problem)
            continue
        label = event_label(indicator, result.reference_period)
        period_problem = reference_period_problem(indicator, result.reference_period)
        if period_problem:
            problems.append(f"{label}: {period_problem}")
            continue
        if not indicator.is_active:
            problems.append(
                f"{label}: '{indicator.name}' is inactive — the collector does not "
                "write to retired indicators"
            )
        wanted: dict[str, Decimal] = {}
        readable = True
        for field in RESULT_FIELDS:
            value, error = parse_decimal(field, getattr(result, field))
            if error:
                readable = False
                problems.append(f"{label}: {error}")
            elif value is not None:
                wanted[field] = value
        if readable and not wanted:
            problems.append(f"{label}: no actual or previous value to record")
        key = (indicator.pk, result.reference_period)
        if key in first_seen:
            problems.append(
                f"{label}: duplicate of result {first_seen[key]} "
                "(same indicator and reference period)"
            )
            continue
        first_seen[key] = number
        prepared.append((result, indicator, wanted, label))

    # Check scheduled events even when an earlier pass already found problems,
    # so one run reports every reason a release cannot be applied.
    candidates: list[tuple[int, PublisherResult, dict[str, object], str, int, date]] = []
    for result, indicator, wanted, label in prepared:
        event = find_event(indicator, result.reference_period)
        if event is None:
            problems.append(f"{label}: no scheduled event for this indicator and reference period")
            continue
        candidates.append(
            (
                event.pk,
                result,
                {**wanted, "source_url": source_url},
                label,
                indicator.pk,
                result.reference_period,
            )
        )
    if problems:
        raise CollectionError(problems)

    def missing_event_problems(events: Mapping[int, Event]) -> list[str]:
        return [
            f"{label}: no scheduled event for this indicator and reference period"
            for event_pk, _, _, label, _, _ in candidates
            if event_pk not in events
        ]

    def changed_event_problems(events: Mapping[int, Event]) -> list[str]:
        """Reject a row that was moved to another identity after validation."""
        return [
            f"{label}: the scheduled event changed while collecting"
            for event_pk, _, _, label, indicator_pk, reference_period in candidates
            if event_pk in events
            and (
                events[event_pk].indicator_id != indicator_pk
                or events[event_pk].reference_period != reference_period
            )
        ]

    if dry_run:
        events = Event.objects.select_related("indicator").in_bulk(
            [event_pk for event_pk, _, _, _, _, _ in candidates]
        )
        problems = missing_event_problems(events) + changed_event_problems(events)
        if problems:
            raise CollectionError(problems)
        return CollectionReport(
            changes=tuple(
                EventChange(events[event_pk], False, _diff(events[event_pk], wanted))
                for event_pk, _, wanted, _, _, _ in candidates
            ),
            attempts=(),
        )

    # Write all of it, or none of it, against events read inside the transaction.
    with transaction.atomic():
        fresh_events = _load_events_for_write([event_pk for event_pk, _, _, _, _, _ in candidates])
        problems = missing_event_problems(fresh_events) + changed_event_problems(fresh_events)
        if problems:
            raise CollectionError(problems)
        attempted_at = timezone.now()
        changes, attempts = [], []
        for event_pk, result, wanted, _, _, _ in candidates:
            event = fresh_events[event_pk]
            change = EventChange(event, False, _diff(event, wanted))
            if change.changes:
                apply_changes(event, change.changes)
            evidence = str(result.evidence or "").strip()
            attempts.append(
                _record_success(
                    event,
                    change,
                    attempted_at=attempted_at,
                    source_url=source_url,
                    retrieved_at=retrieved_at,
                    parser_version=parser_version,
                    notes="\n".join(part for part in (str(notes or "").strip(), evidence) if part),
                )
            )
            changes.append(change)
    return CollectionReport(tuple(changes), tuple(attempts))


def record_failure(
    events: Iterable[Event],
    *,
    source_url: str,
    parser_version: str,
    error: str,
    next_attempt_at: datetime | None = None,
    next_attempt_delays: Mapping[int, timedelta | None] | None = None,
    preserve_status_for: Iterable[int] = (),
    retrieved_at: datetime | None = None,
    notes: str = "",
) -> list[FetchAttempt]:
    """Record that an attempt against each of ``events`` failed, and what happens next.

    Stored values are never touched: a failed fetch is not an empty result. The
    attempt is logged, and each event's state gains one failed attempt and the
    error. ``next_attempt_at`` is when to retry; None means retries have run out
    and the event is left for the daily reconciliation sweep. ``next_attempt_delays``
    may instead give each event ID a delay from the actual attempt timestamp while
    keeping one fetch's failure attempts and state updates in this same transaction.
    ``preserve_status_for`` records the failed attempt without requeuing those event
    IDs or consuming their retry budget, used when a forced diagnostic fails against
    an already-collected event.
    """
    targets = list(dict.fromkeys(events))
    retry_delays = dict(next_attempt_delays) if next_attempt_delays is not None else None
    preserve_status = set(preserve_status_for)
    problems = _check_evidence(source_url, parser_version)
    if not targets:
        problems.append("no events to record")
    elif not preserve_status <= {event.pk for event in targets}:
        problems.append("preserve_status_for must contain only target event IDs")
    if not isinstance(error, str) or not error.strip():
        problems.append("error is required: a failed attempt must say why")
    if retry_delays is not None:
        if next_attempt_at is not None:
            problems.append("use either next_attempt_at or next_attempt_delays, not both")
        if set(retry_delays) != {event.pk for event in targets}:
            problems.append("next_attempt_delays must contain exactly the target event IDs")
    for name, value in (("retrieved_at", retrieved_at), ("next_attempt_at", next_attempt_at)):
        if value is not None:
            timestamp_problem = _aware_datetime_problem(name, value)
            if timestamp_problem:
                problems.append(timestamp_problem)
    for event_pk, delay in (retry_delays or {}).items():
        if delay is not None and (not isinstance(delay, timedelta) or delay <= timedelta(0)):
            problems.append(f"next_attempt_delays[{event_pk}] must be a positive duration")
    if problems:
        raise CollectionError(problems)

    with transaction.atomic():
        attempted_at = timezone.now()
        attempts = []
        for event in targets:
            if retry_delays is None:
                event_next_attempt = next_attempt_at
            else:
                delay = retry_delays[event.pk]
                event_next_attempt = attempted_at + delay if delay is not None else None
            state = CollectionState.objects.filter(event_id=event.pk).first()
            if event.pk in preserve_status and state is not None:
                status = state.status
                event_next_attempt = state.next_attempt_at
            else:
                status = (
                    CollectionState.Status.RETRYING
                    if event_next_attempt is not None
                    else CollectionState.Status.EXHAUSTED
                )
            # By id, so nothing gets cached on the caller's instance (see _set_state).
            attempts.append(
                FetchAttempt.objects.create(
                    event_id=event.pk,
                    attempted_at=attempted_at,
                    outcome=FetchAttempt.Outcome.FAILED,
                    source_url=source_url,
                    retrieved_at=retrieved_at,
                    parser_version=parser_version,
                    error=error,
                    notes=notes,
                )
            )
            attempt_count = (
                state.attempt_count
                if event.pk in preserve_status and state is not None
                else (state.attempt_count if state is not None else 0) + 1
            )
            _set_state(
                event,
                status=status,
                attempt_count=attempt_count,
                next_attempt_at=event_next_attempt,
                last_attempt_at=attempted_at,
                last_error=error,
            )
    return attempts
