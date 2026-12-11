"""Issues & Feedback pages: the issue list, the issue page with its timeline, and triage.

While the feature is off every page answers 404. Administrators get a short note pointing at
the Settings page instead of a bare 404, so the nav item isn't a dead end for them.
"""

import json

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from nautobot.apps.forms import BootstrapMixin, StaticSelect2, StaticSelect2Multiple
from nautobot.apps.views import (
    ObjectBulkDestroyViewMixin,
    ObjectChangeLogViewMixin,
    ObjectDestroyViewMixin,
    ObjectDetailViewMixin,
    ObjectEditViewMixin,
    ObjectListViewMixin,
)
from rest_framework.decorators import action

from . import issues as issue_rules
from .filters import WorkflowIssueFilterSet
from .models import (
    ISSUE_KIND_CHOICES,
    ISSUE_SEVERITY_CHOICES,
    ISSUE_STATUS_CHOICES,
    ISSUE_STATUS_DUPLICATE,
    WorkflowIssue,
)
from .settings_helpers import issues_enabled
from .tables import WorkflowIssueTable, issue_severity_badge, issue_status_badge

User = get_user_model()


class WorkflowIssueFilterForm(BootstrapMixin, forms.Form):
    """Filter drawer for the issue list."""

    model = WorkflowIssue
    q = forms.CharField(required=False, label="Search")
    status = forms.MultipleChoiceField(required=False, choices=ISSUE_STATUS_CHOICES, widget=StaticSelect2Multiple())
    kind = forms.MultipleChoiceField(required=False, choices=ISSUE_KIND_CHOICES, widget=StaticSelect2Multiple())
    severity = forms.MultipleChoiceField(required=False, choices=ISSUE_SEVERITY_CHOICES, widget=StaticSelect2Multiple())
    workflow = forms.CharField(required=False, label="Workflow (key)")
    is_open = forms.NullBooleanField(
        required=False, label="Open", widget=forms.Select(choices=[("", "Any"), ("true", "Open"), ("false", "Closed")])
    )


class WorkflowIssueTriageForm(BootstrapMixin, forms.ModelForm):
    """Triage: status, severity, assignee and duplicate. Evidence and the report text aren't editable."""

    assignee = forms.ModelChoiceField(
        queryset=User.objects.filter(is_active=True).order_by("username"),
        required=False,
        widget=StaticSelect2(),
        help_text="Who is working on it.",
    )
    duplicate_of = forms.ModelChoiceField(
        queryset=WorkflowIssue.objects.all(),
        required=False,
        widget=StaticSelect2(),
        help_text="Needed when the status is Duplicate.",
    )

    class Meta:
        """Form options."""

        model = WorkflowIssue
        fields = ["status", "severity", "assignee", "duplicate_of"]
        widgets = {"status": StaticSelect2(), "severity": StaticSelect2()}

    def __init__(self, *args, **kwargs):
        """Don't offer the issue itself as its own duplicate."""
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["duplicate_of"].queryset = WorkflowIssue.objects.exclude(pk=self.instance.pk)

    def clean(self):
        """A duplicate must say which issue it duplicates."""
        cleaned = super().clean()
        if cleaned.get("status") == ISSUE_STATUS_DUPLICATE and not cleaned.get("duplicate_of"):
            self.add_error("duplicate_of", "Pick the issue this one duplicates.")
        return cleaned


class IssueCommentForm(BootstrapMixin, forms.Form):
    """Add a comment on the issue page."""

    body = forms.CharField(
        label="Comment",
        max_length=issue_rules.MAX_FREE_TEXT,
        widget=forms.Textarea(
            attrs={
                "rows": 4,
                "placeholder": "Add details, steps to reproduce, or what you tried.",
                "aria-describedby": "nwe-issue-comment-help",
            }
        ),
        help_text="Add details, steps to reproduce, or what you tried. Anyone who can see this issue can read it.",
    )


class WorkflowIssueUIViewSet(  # pylint: disable=abstract-method
    ObjectListViewMixin,
    ObjectDetailViewMixin,
    ObjectEditViewMixin,
    ObjectDestroyViewMixin,
    ObjectBulkDestroyViewMixin,
    ObjectChangeLogViewMixin,
):
    """Workflows → Issues."""

    queryset = WorkflowIssue.objects.select_related("workflow", "reporter", "assignee", "resolved_by", "duplicate_of")
    filterset_class = WorkflowIssueFilterSet
    filterset_form_class = WorkflowIssueFilterForm
    table_class = WorkflowIssueTable
    form_class = WorkflowIssueTriageForm
    # Reports are made from the launch and run pages (and the REST API), so there is no Add button.
    action_buttons = ()

    def dispatch(self, request, *args, **kwargs):
        """404 while the feature is off; admins see where to turn it on."""
        if not issues_enabled():
            if getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False):
                return render(request, "nautobot_workflow_engine/issues_off.html", status=404)
            raise Http404("Issues & Feedback is turned off.")
        return super().dispatch(request, *args, **kwargs)

    def get_serializer_class(self):
        """The REST serializer (Nautobot uses it for the data and export views)."""
        from .api.issues import WorkflowIssueSerializer

        return WorkflowIssueSerializer

    def create(self, request, *args, **kwargs):
        """There is no blank add form: people report from the launch and run pages or the API."""
        raise Http404("Issues are reported from a workflow's launch or run page, or the REST API.")

    def form_save(self, form, **kwargs):
        """Apply triage through the same rules as the API, so the change lands on the timeline."""
        changes = {name: form.cleaned_data[name] for name in form.changed_data}
        issue = WorkflowIssue.objects.get(pk=form.instance.pk)
        issue_rules.apply_triage(issue, changes, self.request.user)
        return issue

    def get_extra_context(self, request, instance=None):
        """Badges, the log excerpt, the timeline and the copy-ready bundle for the issue page."""
        context = super().get_extra_context(request, instance)
        if instance is None or self.action != "retrieve":
            return context
        bundle = issue_rules.build_bundle(instance, request.user, request=request)
        excerpt = issue_rules.log_excerpt(instance, request.user)
        run = instance.last_run or instance.first_run
        context.update(
            {
                "issue_status_badge": issue_status_badge(instance),
                "issue_severity_badge": issue_severity_badge(instance),
                "issue_run": run,
                "issue_excerpt": excerpt,
                "issue_failing_step": bundle["failing_step"],
                "issue_inputs_json": json.dumps(bundle["inputs"], indent=2, sort_keys=True, default=str)
                if bundle["inputs"]
                else "",
                "issue_bundle_md": issue_rules.bundle_markdown(bundle),
                "issue_bundle_json": json.dumps(bundle, indent=2, default=str),
                "issue_comments": instance.comments.select_related("author").order_by("created", "pk"),
                "issue_comment_form": IssueCommentForm(),
                "issue_can_comment": issue_rules.can_comment(request.user, instance),
                "issue_can_triage": issue_rules.can_triage(request.user, instance),
                "issue_can_assign_to_me": issue_rules.can_assign_to_me(request.user, instance),
            }
        )
        return context

    @action(detail=True, methods=["post"], url_path="comment", url_name="comment", custom_view_base_action="view")
    def comment(self, request, pk=None):
        """Add a comment from the issue page."""
        issue = get_object_or_404(WorkflowIssue.objects.restrict(request.user, "view"), pk=pk)
        if not issue_rules.can_comment(request.user, issue):
            messages.error(request, "You need Triage issues, or to be the reporter, to comment.")
            return redirect(issue.get_absolute_url())
        form = IssueCommentForm(request.POST)
        if form.is_valid():
            issue_rules.add_comment(issue, request.user, form.cleaned_data["body"])
            messages.success(request, "Comment added.")
        else:
            messages.error(request, "Write a comment first.")
        return redirect(f"{issue.get_absolute_url()}#nwe-issue-timeline")

    @action(
        detail=True,
        # GET is listed so a GET reaches this action and gets a 405; with POST only, the viewset
        # finds no action for GET and falls through to its form view, which fails with a 500.
        methods=["get", "post"],
        url_path="assign-to-me",
        url_name="assign_to_me",
        custom_view_base_action="view",
    )
    def assign_to_me(self, request, pk=None):
        """Assign the issue to the person who clicked "Assign to me", then go back to the page they were on."""
        issue = get_object_or_404(WorkflowIssue.objects.restrict(request.user, "view"), pk=pk)
        if request.method != "POST":
            # The viewset router also maps GET to detail actions; assigning only happens on POST.
            return HttpResponseNotAllowed(["POST"])
        back = request.POST.get("next", "")
        if not back or not url_has_allowed_host_and_scheme(
            back, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            back = issue.get_absolute_url()
        if not issue_rules.can_triage(request.user, issue):
            messages.error(request, "You need Triage issues to assign an issue.")
            return redirect(back)
        if issue.assignee_id == request.user.pk:
            messages.info(request, f"{issue.reference} is already assigned to you.")
            return redirect(back)
        issue_rules.assign_to_me(issue, request.user)
        messages.success(request, f"{issue.reference} is now assigned to you.")
        return redirect(back)
