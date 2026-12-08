"""Idempotently load the indicator catalogue from events.seed_data."""

from django.core.management.base import BaseCommand

from events.models import Indicator
from events.seed_data import INDICATORS, RENAMED, RETIRED


class Command(BaseCommand):
    help = "Load or refresh the indicator catalogue. Safe to run repeatedly."

    def handle(self, *args, **options) -> None:
        # Renames go first, so the renamed rows are matched and refreshed by the
        # loop below. The slug and the events stay with the row.
        renamed = 0
        for old_name, new_name in RENAMED.items():
            if Indicator.objects.filter(name=new_name).exists():
                continue
            renamed += Indicator.objects.filter(name=old_name).update(name=new_name)

        created = 0
        updated = 0
        for row in INDICATORS:
            defaults = {key: value for key, value in row.items() if key != "name"}
            indicator, was_created = Indicator.objects.get_or_create(
                name=row["name"], defaults=defaults
            )
            if was_created:
                created += 1
                continue
            # Refresh metadata for existing rows. is_active is deliberately not
            # in the row: reseeding must never reactivate an indicator the
            # maintainer has retired.
            changed = False
            for field, value in defaults.items():
                if getattr(indicator, field) != value:
                    setattr(indicator, field, value)
                    changed = True
            if changed:
                indicator.save(update_fields=list(defaults))
                updated += 1

        # Retiring is a catalogue decision recorded in RETIRED, so it is
        # reproducible on every database that already has the row.
        retired = Indicator.objects.filter(name__in=RETIRED, is_active=True).update(is_active=False)

        active = Indicator.objects.filter(is_active=True).count()
        total = Indicator.objects.count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Indicators: {created} created, {updated} updated, "
                f"{renamed} renamed, {retired} retired. {active} active of {total}."
            )
        )
