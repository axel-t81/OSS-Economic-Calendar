"""Load release events from CSV batch files. Safe to run repeatedly.

Each row is one release period of one indicator. Rows are matched on
``(indicator, reference_period)`` — the model's unique constraint — so a batch
can be re-run, or re-run with actuals filled in, without duplicating anything.
Blank cells are skipped rather than stored as NULL: the importer only fills,
so re-running an old batch can't wipe a value recorded since (clearing a value
is an admin action).

Nothing is written unless every row of every file validates.
"""

import csv
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from events.models import Event, Indicator

COLUMNS = (
    "indicator",
    "reference_period",
    "release_at",
    "actual",
    "previous",
    "consensus",
    "source_url",
    "notes",
)
REQUIRED_COLUMNS = ("indicator", "reference_period", "release_at")
NUMERIC_COLUMNS = ("actual", "previous", "consensus")
PERIOD_FORMAT = "%Y-%m-%d"
RELEASE_FORMAT = "%Y-%m-%d %H:%M"
QUARTER_START_MONTHS = (1, 4, 7, 10)


@dataclass
class ParsedRow:
    """One validated CSV row; ``values`` holds only the non-blank cells."""

    indicator: Indicator
    reference_period: date
    release_at: datetime
    values: dict[str, object]

    @property
    def label(self) -> str:
        event = Event(indicator=self.indicator, reference_period=self.reference_period)
        return f"{self.indicator.name} · {event.reference_period_label}"


def parse_row(
    cells: dict[str, str], indicators: dict[str, Indicator]
) -> tuple[ParsedRow | None, str | None]:
    """Validate one CSV record: (row, None) when usable, else (None, error)."""
    for column in REQUIRED_COLUMNS:
        if not cells.get(column):
            return None, f"{column} is required"
    indicator = indicators.get(cells["indicator"])
    if indicator is None:
        return None, f"unknown indicator '{cells['indicator']}'"
    if not indicator.is_active:
        return None, f"'{indicator.name}' is inactive — reactivate it in the admin first"
    try:
        reference_period = datetime.strptime(cells["reference_period"], PERIOD_FORMAT).date()
    except ValueError:
        return None, "reference_period must be YYYY-MM-DD"
    if reference_period.day != 1:
        return None, "reference_period must be the first day of the reference month"
    if (
        indicator.frequency == Indicator.Frequency.QUARTERLY
        and reference_period.month not in QUARTER_START_MONTHS
    ):
        return (
            None,
            "reference_period must start a quarter (Jan/Apr/Jul/Oct) for a quarterly indicator",
        )
    try:
        # Wall time as published, interpreted in the project time zone (Sydney) —
        # the same reading the admin gives a typed release time.
        release_at = timezone.make_aware(datetime.strptime(cells["release_at"], RELEASE_FORMAT))
    except ValueError:
        return None, "release_at must be 'YYYY-MM-DD HH:MM' (Sydney time)"
    if release_at.date() < reference_period:
        return None, "release_at is before its reference period"

    values: dict[str, object] = {}
    for column in NUMERIC_COLUMNS:
        if not cells.get(column):
            continue
        try:
            values[column] = Decimal(cells[column])
        except InvalidOperation:
            return None, f"{column} must be a number"
        if not values[column].is_finite():
            return None, f"{column} must be a finite number"
    for column in ("source_url", "notes"):
        if cells.get(column):
            values[column] = cells[column]
    return ParsedRow(indicator, reference_period, release_at, values), None


def read_batch(
    path: Path, indicators: dict[str, Indicator], seen: dict
) -> tuple[list[ParsedRow], list[str]]:
    """Parse and validate one CSV file.

    ``seen`` remembers where each key first appeared, across every file in the run.
    """
    rows: list[ParsedRow] = []
    errors: list[str] = []
    try:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle, skipinitialspace=True)
            header = [(name or "").strip() for name in (reader.fieldnames or [])]
            missing = [column for column in REQUIRED_COLUMNS if column not in header]
            unexpected = [column for column in header if column and column not in COLUMNS]
            if missing:
                errors.append(f"{path}: missing column(s): {', '.join(missing)}")
            if unexpected:
                errors.append(f"{path}: unexpected column(s): {', '.join(unexpected)}")
            if errors:
                return rows, errors
            for record in reader:
                if record.get(None):
                    errors.append(f"{path}:{reader.line_num}: more cells than columns")
                    continue
                # Keyed by the stripped names the header was checked against, so a
                # padded header ("actual ") can't hide a cell from parse_row.
                cells = {
                    (key or "").strip(): (value or "").strip() for key, value in record.items()
                }
                if not any(cells.values()):
                    continue
                row, error = parse_row(cells, indicators)
                if error:
                    errors.append(f"{path}:{reader.line_num}: {error}")
                    continue
                key = (row.indicator.pk, row.reference_period)
                if key in seen:
                    first_path, first_line = seen[key]
                    errors.append(
                        f"{path}:{reader.line_num}: duplicate of {first_path}:{first_line} "
                        "(same indicator and reference period)"
                    )
                    continue
                seen[key] = (path, reader.line_num)
                rows.append(row)
    except OSError as exc:
        errors.append(f"{path}: {exc.strerror or exc}")
    except UnicodeDecodeError:
        errors.append(f"{path}: not valid UTF-8")
    except csv.Error as exc:
        errors.append(f"{path}: could not parse CSV ({exc})")
    return rows, errors


def _changes(event: Event | None, row: ParsedRow) -> dict[str, object]:
    """Fields the row would set on ``event``: all of them when creating."""
    wanted: dict[str, object] = {"release_at": row.release_at, **row.values}
    if event is None:
        return wanted
    return {field: value for field, value in wanted.items() if getattr(event, field) != value}


def _show(field: str, value: object) -> str:
    if value is None:
        return "—"
    if field == "release_at":
        return timezone.localtime(value).strftime(RELEASE_FORMAT)
    return str(value)


def _describe(event: Event, changes: dict[str, object]) -> str:
    return ", ".join(
        f"{field}: {_show(field, getattr(event, field))} → {_show(field, value)}"
        for field, value in changes.items()
    )


def _apply(rows: list[ParsedRow], write: bool, out) -> tuple[int, int, int]:
    """Create/update from ``rows`` unless ``write`` is False. Returns the counts."""
    created = updated = unchanged = 0
    for row in rows:
        event = Event.objects.filter(
            indicator=row.indicator, reference_period=row.reference_period
        ).first()
        changes = _changes(event, row)
        if event is None:
            created += 1
            out(f"create  {row.label}")
            if write:
                Event.objects.create(
                    indicator=row.indicator, reference_period=row.reference_period, **changes
                )
        elif changes:
            updated += 1
            out(f"update  {row.label} ({_describe(event, changes)})")
            if write:
                for field, value in changes.items():
                    setattr(event, field, value)
                # auto_now only fires for the fields named here.
                event.save(update_fields=[*changes, "updated_at"])
        else:
            unchanged += 1
    return created, updated, unchanged


class Command(BaseCommand):
    help = "Load release events from CSV batch files. Safe to run repeatedly."

    def add_arguments(self, parser) -> None:
        parser.add_argument("csv_files", nargs="+", type=Path, metavar="CSV_FILE")
        parser.add_argument(
            "--dry-run", action="store_true", help="Report what would change without writing."
        )

    def handle(self, *args, **options) -> None:
        indicators = Indicator.objects.in_bulk(field_name="name")
        rows: list[ParsedRow] = []
        errors: list[str] = []
        seen: dict = {}
        for path in options["csv_files"]:
            file_rows, file_errors = read_batch(path, indicators, seen)
            rows.extend(file_rows)
            errors.extend(file_errors)
        if errors:
            raise CommandError(
                "Nothing was imported:\n" + "\n".join(f"  {error}" for error in errors)
            )

        write = not options["dry_run"]
        prefix = "" if write else "DRY RUN "
        # Everything loads or nothing does.
        with transaction.atomic() if write else nullcontext():
            created, updated, unchanged = _apply(
                rows, write, lambda line: self.stdout.write(f"{prefix}{line}")
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Events: {created} created, {updated} updated, {unchanged} unchanged."
            )
        )
