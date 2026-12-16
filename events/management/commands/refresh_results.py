"""Collect due publisher results or run the independent daily reconciliation."""

import logging
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from events.collector import (
    RUN_INTERVAL_SECONDS,
    Collector,
    CollectorLock,
    RunReport,
    reconciliation_due,
)
from events.services import describe_changes

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Refresh registered event results, with bounded retries and daily reconciliation."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--reconcile",
            action="store_true",
            help="Recheck missing results and the configured recent revision window.",
        )
        filters = parser.add_mutually_exclusive_group()
        filters.add_argument("--event-id", type=int, help="Restrict this run to one event ID.")
        filters.add_argument(
            "--indicator", help="Restrict this run to one indicator's exact name or slug."
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Fetch and preview without any database writes."
        )
        parser.add_argument(
            "--run",
            action="store_true",
            help="Run in the foreground, checking persisted work every minute.",
        )

    def handle(self, *args, **options) -> None:
        if options["run"] and (
            options["reconcile"]
            or options["dry_run"]
            or options["event_id"] is not None
            or options["indicator"] is not None
        ):
            raise CommandError("--run cannot be combined with filters, --reconcile or --dry-run")
        collector = Collector()
        if options["run"]:
            self._run_forever(collector)
            return
        with CollectorLock() as acquired:
            if not acquired:
                self.stdout.write("Collector already running; no work performed.")
                return
            self._execute(
                collector,
                reconcile=options["reconcile"],
                event_id=options["event_id"],
                indicator=options["indicator"],
                dry_run=options["dry_run"],
            )

    def _execute(
        self,
        collector: Collector,
        *,
        reconcile: bool = False,
        event_id: int | None = None,
        indicator: str | None = None,
        dry_run: bool = False,
        now=None,
        quiet_empty: bool = False,
    ) -> RunReport:
        report = collector.run(
            reconcile=reconcile,
            event_id=event_id,
            indicator=indicator,
            dry_run=dry_run,
            now=now or timezone.now(),
        )
        if quiet_empty and not report.releases:
            return report
        self._render(report, dry_run=dry_run)
        return report

    def _render(self, report: RunReport, *, dry_run: bool) -> None:
        prefix = "DRY RUN " if dry_run else ""
        for release in report.releases:
            if release.failed:
                labels = ", ".join(str(event) for event in release.events)
                self.stderr.write(
                    self.style.ERROR(
                        f"{prefix}FAILED {release.registration.source_release} "
                        f"[{labels}]: {release.error}"
                    )
                )
                continue
            for change in release.changes:
                detail = f" ({describe_changes(change.changes)})" if change.changes else ""
                self.stdout.write(f"{prefix}{change.outcome.upper():9} {change.label}{detail}")
        action = "previewed" if dry_run else "collected"
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}{report.mode.title()} results: {report.succeeded_count} releases "
                f"{action}, {report.failed_count} failed; {report.updated_count} updated, "
                f"{report.unchanged_count} unchanged; {report.event_count} events."
            )
        )
        if report.reconciliation_recorded:
            self.stdout.write(f"{prefix}Daily reconciliation completion recorded.")

    def _run_forever(self, collector: Collector) -> None:
        with CollectorLock() as acquired:
            if not acquired:
                self.stdout.write("Collector already running; no work performed.")
                return
            self.stdout.write(
                f"Collector runner started; checking every {RUN_INTERVAL_SECONDS} seconds."
            )
            try:
                while True:
                    now = timezone.now()
                    try:
                        if reconciliation_due(now):
                            self._execute(collector, reconcile=True, now=now)
                        self._execute(collector, now=now, quiet_empty=True)
                    except Exception as exc:
                        # A transient database or adapter error must not kill the
                        # always-on runner; keep the type only out of diagnostics.
                        logger.error("Collector tick failed: %s", type(exc).__name__)
                        self.stderr.write(
                            self.style.ERROR(
                                f"Collector tick failed ({type(exc).__name__}); "
                                "will retry on the next interval."
                            )
                        )
                    finally:
                        close_old_connections()
                    time.sleep(RUN_INTERVAL_SECONDS)
            except KeyboardInterrupt:
                self.stdout.write("Collector runner stopped.")
            finally:
                close_old_connections()
