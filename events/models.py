"""Core domain models: Indicator (catalogue), Event (one release period) and the
records the automated result collector keeps about its work."""

from decimal import Decimal

from django.db import models
from django.utils import timezone
from django.utils.text import slugify


class Indicator(models.Model):
    """A named economic data series that is tracked on the calendar.

    One row per series exactly as it should be displayed — QoQ and YoY views of the
    same statistical release are separate indicators. The parent release that a
    series belongs to is named in ``source_release`` (e.g. "Labour Force, Australia").
    """

    class Frequency(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        QUARTERLY = "quarterly", "Quarterly"
        IRREGULAR = "irregular", "Irregular"

    class Measure(models.TextChoices):
        MOM = "mom", "vs previous month"
        QOQ = "qoq", "vs previous quarter"
        YOY = "yoy", "vs same period last year"
        LEVEL = "level", "Level (index or value)"
        SIX_MONTH_ANNUALISED = "6m_ann", "6-month annualised growth"

    class Source(models.TextChoices):
        ABS = "abs", "Australian Bureau of Statistics"
        RBA = "rba", "Reserve Bank of Australia"
        WESTPAC_MI = "westpac_mi", "Westpac-Melbourne Institute"
        SP_GLOBAL = "sp_global", "S&P Global"
        TD_MI = "td_mi", "TD Securities-Melbourne Institute"
        AI_GROUP = "ai_group", "Ai Group"
        COTALITY = "cotality", "Cotality"
        NAB = "nab", "National Australia Bank"
        ANZ = "anz", "ANZ"

    name = models.CharField(
        max_length=200,
        unique=True,
        help_text="Source-faithful label for this series, e.g. 'Consumer Price Index (YoY)'.",
    )
    slug = models.SlugField(max_length=220, unique=True, editable=False)
    standard_name = models.CharField(
        max_length=200,
        blank=True,
        help_text=(
            "Generic, country-agnostic concept (e.g. 'CPI (YoY)') used to compare "
            "indicators across countries once non-AU calendars exist."
        ),
    )
    country = models.CharField(
        max_length=2,
        default="AU",
        help_text="ISO 3166-1 alpha-2 country code.",
    )
    frequency = models.CharField(max_length=12, choices=Frequency.choices)
    measure = models.CharField(max_length=6, choices=Measure.choices)
    unit = models.CharField(
        max_length=16,
        help_text="Display unit for values, e.g. '%', 'k persons', 'index', 'AUD m', 'pp'.",
    )
    source = models.CharField(max_length=16, choices=Source.choices)
    source_release = models.CharField(
        max_length=200,
        help_text="Parent statistical release, e.g. 'Labour Force, Australia'.",
    )
    source_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(
        default=True,
        help_text="Untick to retire an indicator without deleting its event history.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs) -> None:
        # Slugs are generated once and then kept stable, so renaming an indicator
        # later does not break any URLs that reference it.
        if not self.slug:
            base = slugify(self.name) or "indicator"
            slug = base
            suffix = 2
            while Indicator.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{suffix}"
                suffix += 1
            self.slug = slug
        super().save(*args, **kwargs)


class Event(models.Model):
    """One release period of an indicator: the calendar's core record.

    Lifecycle: created ahead of release with consensus (and, during cold-start,
    a manually entered previous), then updated with the actual once published.

    Two dates, deliberately separate:
      - ``reference_period`` — the window the data describes (first day of the
        reference month/quarter; e.g. Q3 GDP is 2026-07-01).
      - ``release_at`` — when the source actually publishes (e.g. early December,
        11:30am Sydney). The past/future split and the daily digest key off this.
    """

    indicator = models.ForeignKey(Indicator, on_delete=models.PROTECT, related_name="events")
    reference_period = models.DateField(
        help_text="First day of the reference month/quarter that the data describes."
    )
    release_at = models.DateTimeField(help_text="Scheduled/actual publication time (Sydney).")
    actual = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    previous = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    consensus = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    source_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-release_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["indicator", "reference_period"],
                name="unique_indicator_reference_period",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.indicator.name} - {self.reference_period_label}"

    @property
    def is_past(self) -> bool:
        return timezone.now() >= self.release_at

    @property
    def surprise(self) -> Decimal | None:
        """Actual minus consensus; None until both are recorded."""
        if self.actual is None or self.consensus is None:
            return None
        return self.actual - self.consensus

    @property
    def reference_period_label(self) -> str:
        """Display label for the reference window: 'OCT 2026' or 'Q3 2026'."""
        if self.indicator.frequency == Indicator.Frequency.QUARTERLY:
            quarter = (self.reference_period.month - 1) // 3 + 1
            return f"Q{quarter} {self.reference_period.year}"
        return self.reference_period.strftime("%b %Y").upper()


class CollectionState(models.Model):
    """The collector's bookkeeping for one event: what to try next, and how the last try went.

    A snapshot, not a history — rewritten on every recorded attempt, and created
    by the first one. ``last_attempt_at``, ``attempt_count``, ``next_attempt_at``,
    ``status`` and ``last_error`` describe the latest attempt of either kind;
    ``last_success_at``, ``retrieved_at``, ``source_url`` and ``parser_version``
    describe the last attempt that succeeded.
    """

    class Status(models.TextChoices):
        COLLECTED = "collected", "Collected"
        RETRYING = "retrying", "Retry scheduled"
        EXHAUSTED = "exhausted", "Retries exhausted"

    event = models.OneToOneField(Event, on_delete=models.CASCADE, related_name="collection_state")
    status = models.CharField(max_length=12, choices=Status.choices)
    next_attempt_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the collector should try next; blank once collected, or when retries run out."
        ),
    )
    attempt_count = models.PositiveIntegerField(
        default=0, help_text="Failed attempts in a row; reset to 0 by a successful one."
    )
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    retrieved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the publisher page behind the stored values was last retrieved.",
    )
    source_url = models.URLField(
        blank=True, help_text="Publisher page the stored values were read from."
    )
    parser_version = models.CharField(
        max_length=100, blank=True, help_text="Adapter name and version behind the stored values."
    )
    last_error = models.TextField(
        blank=True, help_text="Why the latest attempt failed; blank when it succeeded."
    )

    def __str__(self) -> str:
        return f"{self.event} · {self.get_status_display()}"


class CollectorState(models.Model):
    """Process-wide collector bookkeeping; the engine maintains one row with pk=1."""

    last_reconciliation_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the last successful, unfiltered daily reconciliation finished.",
    )
    last_reconciliation_attempt_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the last full daily reconciliation was attempted, successful or not.",
    )
    last_reconciliation_for_date = models.DateField(
        null=True,
        blank=True,
        help_text="Sydney date whose full reconciliation last completed successfully.",
    )
    reconciliation_failure_count = models.PositiveSmallIntegerField(
        default=0,
        help_text="Failed full reconciliation attempts since the last success or Sydney-day reset.",
    )

    def __str__(self) -> str:
        if self.last_reconciliation_at is None:
            return "Daily reconciliation has not completed"
        when = timezone.localtime(self.last_reconciliation_at).strftime("%Y-%m-%d %H:%M")
        return f"Last daily reconciliation: {when}"


class FetchAttempt(models.Model):
    """One collector attempt against one event's publisher release. Append-only.

    A release that publishes several indicators gives one row per event, all
    sharing ``attempted_at``. Rows are never edited or deleted: a later try adds
    a row, and the :class:`ResultRevision` rows hang off the ones that changed a
    value. ``event`` is protected so that a collection history outlives attempts
    to tidy the calendar.
    """

    class Outcome(models.TextChoices):
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="fetch_attempts")
    # Set by events.services whenever an attempt is recorded; the admin shows
    # attempts read-only, and the field stays editable on the model so a fixture
    # dump keeps it.
    attempted_at = models.DateTimeField(help_text="When the attempt was recorded.")
    outcome = models.CharField(max_length=12, choices=Outcome.choices)
    source_url = models.URLField(help_text="Publisher page that was fetched.")
    retrieved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the page was retrieved; blank when the fetch failed before that.",
    )
    parser_version = models.CharField(max_length=100, help_text="Adapter name and version.")
    error = models.TextField(
        blank=True, help_text="Why the attempt failed; blank when it succeeded."
    )
    notes = models.TextField(
        blank=True, help_text="Parser/evidence notes: where on the page the values were read."
    )

    class Meta:
        ordering = ["-attempted_at", "-pk"]

    def __str__(self) -> str:
        when = timezone.localtime(self.attempted_at).strftime("%Y-%m-%d %H:%M")
        return f"{self.event} · {self.get_outcome_display().lower()} · {when}"


class ResultRevision(models.Model):
    """One automated change to an event's ``actual`` or ``previous``. Append-only.

    The first collected value is recorded too, with ``old_value`` blank, so the
    trail holds every value the collector has ever written, each pointing at the
    attempt (source page, retrieval time, parser) it came from.
    """

    class Field(models.TextChoices):
        ACTUAL = "actual", "Actual"
        PREVIOUS = "previous", "Previous"

    event = models.ForeignKey(Event, on_delete=models.PROTECT, related_name="revisions")
    attempt = models.ForeignKey(FetchAttempt, on_delete=models.PROTECT, related_name="revisions")
    field = models.CharField(max_length=8, choices=Field.choices)
    old_value = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    new_value = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        # Newest attempt first, ordered by id so no join is needed for the sort.
        ordering = ["-attempt_id", "field"]
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "field"], name="unique_revision_attempt_field"
            ),
        ]

    def __str__(self) -> str:
        old = "—" if self.old_value is None else self.old_value
        return f"{self.event} · {self.field}: {old} → {self.new_value}"
