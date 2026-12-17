"""Filters for nautobot_workflow_engine."""

import uuid

import django_filters
from django.contrib.contenttypes.models import ContentType
from nautobot.apps.filters import BaseFilterSet, NautobotFilterSet, SearchFilter, TagFilter

from .freezes import STATE_CHOICES, freeze_state
from .models import (
    EMAIL_DELIVERY_EVENT_CHOICES,
    EMAIL_RESULT_CHOICES,
    ISSUE_CLOSED_STATUSES,
    ISSUE_KIND_CHOICES,
    ISSUE_SEVERITY_CHOICES,
    ISSUE_STATUS_CHOICES,
    ChangeFreeze,
    IssueDelivery,
    IssueEmailChannel,
    Workflow,
    WorkflowIssue,
    WorkflowRun,
    WorkflowRunObjectReference,
)


class WorkflowFilterSet(NautobotFilterSet):
    """FilterSet for Workflow model."""

    q = SearchFilter(
        filter_predicates={
            "name": "icontains",
            "key": "icontains",
            "description": "icontains",
            "category": "icontains",
        },
    )
    # Nautobot tags, by name or ID. Several tags match workflows that carry all of them.
    tags = TagFilter()

    class Meta:
        """Meta class for WorkflowFilterSet."""

        model = Workflow
        fields = ["git_status", "managed_by", "enabled", "archived", "category", "tags"]


def content_type_for_label(label):
    """Return the ContentType for an ``app_label.model`` string, or None."""
    if not isinstance(label, str) or label.count(".") != 1:
        return None
    app_label, model = label.strip().lower().split(".")
    try:
        return ContentType.objects.get_by_natural_key(app_label, model)
    except ContentType.DoesNotExist:
        return None


def runs_referencing(queryset, object_id, content_type=None):
    """Narrow ``queryset`` to runs whose form picked the object ``object_id`` (optionally of one type)."""
    refs = WorkflowRunObjectReference.objects.filter(object_id=object_id)
    if content_type is not None:
        refs = refs.filter(content_type=content_type)
    return queryset.filter(pk__in=refs.values("workflow_run_id"))


class WorkflowRunFilterSet(BaseFilterSet):
    """FilterSet for workflow runs: search plus "runs that used this object"."""

    q = SearchFilter(
        filter_predicates={
            "workflow__name": "icontains",
            "workflow__key": "icontains",
            "workflow__category": "icontains",
            "requested_by__username": "icontains",
            "status": "icontains",
            "schedule_change_ticket": "icontains",
            "search_text": "icontains",
        },
    )
    workflow = django_filters.CharFilter(field_name="workflow__key", label="Workflow (key)")
    status = django_filters.MultipleChoiceFilter(choices=WorkflowRun.STATUS_CHOICES)
    user = django_filters.CharFilter(field_name="requested_by__username", label="Started by (username)")
    referenced_object = django_filters.CharFilter(method="filter_referenced_object", label="Used object (ID)")
    referenced_object_type = django_filters.CharFilter(
        method="filter_referenced_object_type", label="Used object type (app_label.model)"
    )

    class Meta:
        """Meta class for WorkflowRunFilterSet."""

        model = WorkflowRun
        fields = ["id"]

    def filter_referenced_object(self, queryset, name, value):  # pylint: disable=unused-argument
        """Runs whose form picked this object, optionally limited by ``referenced_object_type``."""
        try:
            object_id = uuid.UUID(str(value).strip())
        except (TypeError, ValueError):
            return queryset.none()
        content_type = None
        type_label = self.data.get("referenced_object_type") if hasattr(self.data, "get") else None
        if type_label:
            content_type = content_type_for_label(type_label)
            if content_type is None:
                return queryset.none()
        return runs_referencing(queryset, object_id, content_type)

    def filter_referenced_object_type(self, queryset, name, value):  # pylint: disable=unused-argument
        """Runs whose form picked any object of this type, unless a single object is also given."""
        if hasattr(self.data, "get") and self.data.get("referenced_object"):
            return queryset  # applied together with referenced_object
        content_type = content_type_for_label(value)
        if content_type is None:
            return queryset.none()
        refs = WorkflowRunObjectReference.objects.filter(content_type=content_type)
        return queryset.filter(pk__in=refs.values("workflow_run_id"))


__all__ = ("WorkflowFilterSet", "WorkflowRunFilterSet", "content_type_for_label", "runs_referencing")


class ChangeFreezeFilterSet(BaseFilterSet):
    """Filter change freezes by text, state, kind and whether they are on."""

    q = SearchFilter(filter_predicates={"name": "icontains", "message": "icontains"})
    state = django_filters.MultipleChoiceFilter(method="filter_state", label="State", choices=STATE_CHOICES)

    class Meta:
        model = ChangeFreeze
        fields = ["id", "name", "enabled", "kind", "applies_to_all", "timezone"]

    def filter_state(self, queryset, name, value):  # pylint: disable=unused-argument
        """State is computed from the schedule, so it is filtered in Python."""
        if not value:
            return queryset
        wanted = set(value)
        ids = [freeze.pk for freeze in queryset if freeze_state(freeze) in wanted]
        return queryset.filter(pk__in=ids)


class WorkflowIssueFilterSet(BaseFilterSet):
    """Filter issues by text, workflow, status, kind, severity, people, fingerprint and activity."""

    q = SearchFilter(
        filter_predicates={
            "title": "icontains",
            "description": "icontains",
            "workflow_key": "icontains",
            "workflow_name": "icontains",
            "step_name": "icontains",
            "error_type": "icontains",
        },
    )
    workflow = django_filters.CharFilter(field_name="workflow_key", label="Workflow (key)")
    status = django_filters.MultipleChoiceFilter(choices=ISSUE_STATUS_CHOICES)
    kind = django_filters.MultipleChoiceFilter(choices=ISSUE_KIND_CHOICES)
    severity = django_filters.MultipleChoiceFilter(choices=ISSUE_SEVERITY_CHOICES)
    reporter = django_filters.CharFilter(field_name="reporter__username", label="Reporter (username)")
    assignee = django_filters.CharFilter(field_name="assignee__username", label="Assignee (username)")
    is_open = django_filters.BooleanFilter(method="filter_is_open", label="Open")
    updated_since = django_filters.IsoDateTimeFilter(
        field_name="last_updated", lookup_expr="gte", label="Updated since"
    )

    class Meta:
        """Meta class for WorkflowIssueFilterSet."""

        model = WorkflowIssue
        fields = ["id", "number", "fingerprint", "step_name", "error_type"]

    def filter_is_open(self, queryset, name, value):  # pylint: disable=unused-argument
        """Open means not resolved, won't fix or duplicate."""
        if value is None:
            return queryset
        if value:
            return queryset.exclude(status__in=ISSUE_CLOSED_STATUSES)
        return queryset.filter(status__in=ISSUE_CLOSED_STATUSES)


class IssueEmailChannelFilterSet(BaseFilterSet):
    """Filter email channels by name, server and address."""

    q = SearchFilter(
        filter_predicates={
            "name": "icontains",
            "description": "icontains",
            "host": "icontains",
            "from_address": "icontains",
        },
    )

    class Meta:
        """Meta class for IssueEmailChannelFilterSet."""

        model = IssueEmailChannel
        fields = ["id", "name", "enabled", "host", "security"]


class IssueDeliveryFilterSet(BaseFilterSet):
    """Filter the issue email log by issue, event, result, recipient and time."""

    q = SearchFilter(
        filter_predicates={
            "recipient": "icontains",
            "subject": "icontains",
            "error": "icontains",
            "channel_name": "iexact",
        }
    )
    issue = django_filters.UUIDFilter(field_name="issue_id", label="Issue (id)")
    event = django_filters.MultipleChoiceFilter(choices=EMAIL_DELIVERY_EVENT_CHOICES)
    result = django_filters.MultipleChoiceFilter(choices=EMAIL_RESULT_CHOICES)
    since = django_filters.IsoDateTimeFilter(field_name="created", lookup_expr="gte", label="Since")

    class Meta:
        """Meta class for IssueDeliveryFilterSet."""

        model = IssueDelivery
        fields = ["id", "recipient", "channel_name"]
