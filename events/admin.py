"""Admin for the indicator catalogue, release events and the collector's audit trail.

The Event changelist is the day-to-day data-entry surface: create the event
ahead of release with consensus, then record the actual on the day.

Collection state, fetch attempts and result revisions record what the automated
collector did, so they are shown — alongside each event, and in changelists of
their own — but never added, edited or deleted from here.
"""

from django.contrib import admin

from .models import CollectionState, CollectorState, Event, FetchAttempt, Indicator, ResultRevision
from .services import FieldChange, describe_changes


class AuditAdmin(admin.ModelAdmin):
    """Changelist plus read-only detail page for an append-only record."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class AuditInline:
    """Mixed into an inline so it lists the existing rows and offers nothing else."""

    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CollectionStateInline(AuditInline, admin.StackedInline):
    model = CollectionState
    verbose_name_plural = "Collection state"
    fields = readonly_fields = (
        "status",
        "attempt_count",
        "next_attempt_at",
        "last_attempt_at",
        "last_success_at",
        "retrieved_at",
        "source_url",
        "parser_version",
        "last_error",
    )


class FetchAttemptInline(AuditInline, admin.TabularInline):
    model = FetchAttempt
    fields = readonly_fields = (
        "attempted_at",
        "outcome",
        "changes",
        "source_url",
        "parser_version",
        "error",
    )

    def get_queryset(self, request):
        # The "Changed" column reads each attempt's revisions.
        return super().get_queryset(request).prefetch_related("revisions")

    @admin.display(description="Changed")
    def changes(self, attempt):
        return describe_changes(
            FieldChange(revision.field, revision.old_value, revision.new_value)
            for revision in attempt.revisions.all()
        )


@admin.register(Indicator)
class IndicatorAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "standard_name",
        "country",
        "frequency",
        "measure",
        "unit",
        "source",
        "source_release",
        "is_active",
    )
    list_filter = ("country", "frequency", "source", "is_active")
    search_fields = ("name", "standard_name", "source_release")


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = (
        "indicator",
        "reference_period_label",
        "release_at",
        "actual",
        "previous",
        "consensus",
        "is_past",
        "collection_status",
    )
    list_select_related = ("indicator", "collection_state")
    list_filter = (
        "indicator__country",
        "indicator__frequency",
        "indicator__source",
        "collection_state__status",
    )
    search_fields = ("indicator__name",)
    date_hierarchy = "release_at"
    autocomplete_fields = ["indicator"]
    readonly_fields = ("created_at", "updated_at")
    inlines = [CollectionStateInline, FetchAttemptInline]

    def get_inlines(self, request, obj=None):
        # Both inlines are read-only, so they never carry POST data: leaving them
        # out of a POST avoids binding formsets that would demand management-form
        # fields. An event the collector has never touched has nothing to show,
        # so its page (and the add page) leaves the empty sections out too.
        if obj is None or request.method == "POST":
            return []
        inlines = []
        if CollectionState.objects.filter(event=obj).exists():
            inlines.append(CollectionStateInline)
        if obj.fetch_attempts.exists():
            inlines.append(FetchAttemptInline)
        return inlines

    @admin.display(description="Collection", ordering="collection_state__status")
    def collection_status(self, event):
        try:
            return event.collection_state.get_status_display()
        except CollectionState.DoesNotExist:
            return "—"

    def save_model(self, request, obj, form, change):
        """Cold-start helper: leave `previous` blank and it is filled from the
        same indicator's most recent earlier recorded actual. A typed value
        always wins, so a revised "previous" from the source can be entered
        deliberately."""
        if obj.previous is None and obj.indicator_id:
            candidates = Event.objects.filter(
                indicator_id=obj.indicator_id,
                reference_period__lt=obj.reference_period,
                actual__isnull=False,
            )
            if obj.pk:
                # The stored row still carries the pre-edit reference period, so
                # an edit that moves the period forward could otherwise match
                # this event's own row and copy its actual into previous.
                candidates = candidates.exclude(pk=obj.pk)
            latest = candidates.order_by("-reference_period").first()
            if latest is not None:
                obj.previous = latest.actual
        super().save_model(request, obj, form, change)


class ResultRevisionInline(AuditInline, admin.TabularInline):
    model = ResultRevision
    fields = readonly_fields = ("field", "old_value", "new_value")
    verbose_name = "value changed by this attempt"
    verbose_name_plural = "values changed by this attempt"


@admin.register(CollectorState)
class CollectorStateAdmin(AuditAdmin):
    list_display = (
        "__str__",
        "last_reconciliation_at",
        "last_reconciliation_attempt_at",
        "last_reconciliation_for_date",
        "reconciliation_failure_count",
    )


@admin.register(FetchAttempt)
class FetchAttemptAdmin(AuditAdmin):
    list_display = ("attempted_at", "outcome", "event", "parser_version", "source_url", "error")
    list_select_related = ("event__indicator",)
    list_filter = ("outcome", "parser_version")
    search_fields = ("event__indicator__name", "source_url", "error", "notes")
    date_hierarchy = "attempted_at"
    inlines = [ResultRevisionInline]


@admin.register(ResultRevision)
class ResultRevisionAdmin(AuditAdmin):
    list_display = ("attempt", "field", "old_value", "new_value")
    list_select_related = ("attempt__event__indicator",)
    list_filter = ("field", "attempt__outcome")
    search_fields = ("event__indicator__name",)
