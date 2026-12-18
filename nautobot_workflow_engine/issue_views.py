"""Issues & Feedback pages: the issue list, the issue page with its timeline, and triage.

While the feature is off every page answers 404. Administrators get a short note pointing at
the Settings page instead of a bare 404, so the nav item isn't a dead end for them.
"""

import json

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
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

from . import issue_evidence, issue_replay, redaction
from . import issues as issue_rules
from .filters import WorkflowIssueFilterSet
from .models import (
    ISSUE_KIND_CHOICES,
    ISSUE_KIND_FEATURE_REQUEST,
    ISSUE_KIND_PROBLEM,
    ISSUE_KIND_QUESTION,
    ISSUE_SEVERITY_CHOICES,
    ISSUE_STATUS_CHOICES,
    ISSUE_STATUS_DUPLICATE,
    Workflow,
    WorkflowIssue,
    WorkflowRun,
)
from .settings_helpers import issue_reports_per_hour, issues_enabled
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


REPORT_KIND_LABELS = {
    ISSUE_KIND_PROBLEM: "Problem: something isn't working",
    ISSUE_KIND_QUESTION: "Question: I'm not sure how this works",
    ISSUE_KIND_FEATURE_REQUEST: "Feature request: I'd like a change",
}


class ReportProblemForm(BootstrapMixin, forms.Form):
    """The Report a problem form. Evidence is never on it: the server takes that from the run."""

    kind = forms.ChoiceField(label="What kind of report is this?", widget=forms.RadioSelect, initial=ISSUE_KIND_PROBLEM)
    workflow = forms.ModelChoiceField(
        queryset=Workflow.objects.none(),
        required=False,
        label="Workflow",
        widget=StaticSelect2(),
        help_text="Leave empty if this isn't about one workflow.",
    )
    title = forms.CharField(
        label="Summary",
        max_length=200,
        help_text="One short line, for example “VLAN step fails for site DAL1”.",
    )
    actual = forms.CharField(
        label="What happened?",
        required=False,
        max_length=issue_rules.MAX_FREE_TEXT,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    expected = forms.CharField(
        label="What did you expect to happen?",
        required=False,
        max_length=issue_rules.MAX_FREE_TEXT,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    description = forms.CharField(
        label="Anything else we should know?",
        required=False,
        max_length=issue_rules.MAX_FREE_TEXT,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="For a feature request, say here what you would like. Please don't paste passwords or tokens.",
    )
    run = forms.UUIDField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, user=None, **kwargs):
        """Offer only the kinds and workflows this person may use."""
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["kind"].widget.attrs["class"] = "form-check-input"
        self.fields["kind"].choices = [
            (kind, REPORT_KIND_LABELS.get(kind, kind)) for kind in issue_rules.reportable_kinds()
        ]
        self.fields["workflow"].queryset = Workflow.objects.restrict(user, "view").order_by("name")

    def clean(self):
        """A report about a run belongs to that run's workflow; the run must be one the person can view."""
        cleaned = super().clean()
        run_id = cleaned.get("run")
        self.run = None
        if run_id:
            self.run = (
                WorkflowRun.objects.restrict(self.user, "view").select_related("workflow").filter(pk=run_id).first()
            )
            if self.run is None:
                raise forms.ValidationError("That run isn't available to you, so it can't be attached to a report.")
            cleaned["workflow"] = self.run.workflow
        return cleaned


class ReportProblemView(View):
    """Workflows → Report a problem. Opened from a workflow's launch page or a run page."""

    template_name = "nautobot_workflow_engine/workflowissue_report.html"

    def _gate(self, request):
        if not issues_enabled():
            raise Http404("Issues & Feedback is turned off.")
        if not issue_rules.can_report(request.user):
            raise PermissionDenied("You need the “Report issues” permission to report a problem.")

    def _context(self, request, form, run):
        return {
            "form": form,
            "run": run,
            "limit": issue_reports_per_hour(),
            "can_see_log": bool(run is not None and issue_rules.can_view_debug_log(request.user, run)),
            "preview": self._preview(request, run),
        }

    @staticmethod
    def _preview(request, run):
        """What will be attached to a report about ``run``, for people who may see the Debug Log."""
        if run is None:
            return None
        fields = issue_evidence.capture(run, request.user)
        preview = {
            "step": fields.get("step_name", ""),
            "has_log": bool(fields.get("log_first_line")),
            "lines": None,
            "count": 0,
            "text": "",
        }
        if fields.get("log_first_line") and issue_rules.can_view_debug_log(request.user, run):
            first, last = fields["log_first_line"], fields["log_last_line"]
            lines = (run.log or "").splitlines()[first - 1 : last]
            preview.update(
                {"lines": f"{first}-{last}", "count": len(lines), "text": redaction.redact_text("\n".join(lines))}
            )
        return preview

    def get(self, request):
        """Show the form, prefilled from ?run= or ?workflow=."""
        self._gate(request)
        run = self._run_from_query(request)
        initial = {}
        if run is not None:
            initial.update(run=run.pk, workflow=run.workflow)
        elif request.GET.get("workflow"):
            workflow = Workflow.objects.restrict(request.user, "view").filter(key=request.GET["workflow"]).first()
            if workflow is None:
                raise Http404("No such workflow, or you can't see it.")
            initial["workflow"] = workflow
        form = ReportProblemForm(initial=initial, user=request.user)
        return render(request, self.template_name, self._context(request, form, run))

    def post(self, request):
        """Create the report. The log pointer, inputs and failing step come from the run, not from this form."""
        self._gate(request)
        form = ReportProblemForm(request.POST, user=request.user)
        if form.is_valid():
            data = form.cleaned_data
            if data["kind"] not in issue_rules.reportable_kinds():
                form.add_error("kind", "Pick one of the kinds offered.")
            else:
                try:
                    issue = issue_rules.create_report(
                        request.user,
                        kind=data["kind"],
                        title=data["title"],
                        description=data["description"],
                        expected=data["expected"],
                        actual=data["actual"],
                        workflow=data.get("workflow"),
                        run=form.run,
                    )
                except issue_evidence.ReportLimitReached as exc:
                    form.add_error(None, str(exc))
                else:
                    messages.success(request, f"Thank you. Your report is {issue.reference}.")
                    if request.user.has_perm(issue_rules.VIEW_ISSUE, issue):
                        return redirect(issue.get_absolute_url())
                    return redirect(self._back(request, form.run, issue))
        run = getattr(form, "run", None)
        return render(
            request, self.template_name, self._context(request, form, run), status=400 if form.errors else 200
        )

    @staticmethod
    def _back(request, run, issue):  # pylint: disable=unused-argument
        """Where someone who can't open issues goes after reporting: back to the run, or the workflow list."""
        if run is not None:
            return reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": run.pk})
        return reverse("plugins:nautobot_workflow_engine:workflows_list")

    @staticmethod
    def _run_from_query(request):
        """The run named in the query string, if this person may view it; 404 otherwise."""
        value = request.GET.get("run")
        if not value:
            return None
        try:
            run = WorkflowRun.objects.restrict(request.user, "view").select_related("workflow").filter(pk=value).first()
        except (ValueError, ValidationError):
            run = None
        if run is None:
            raise Http404("No such run, or you can't see it.")
        return run


def _email_summary(user, issue):
    """``{"sent": n, "other": n, "url": ...}`` for people who may read the email log, or None."""
    from django.db.models import Count, Q

    from .models import EMAIL_RESULT_SENT, IssueDelivery

    if not user.has_perm("nautobot_workflow_engine.view_issuedelivery"):
        return None
    counts = (
        IssueDelivery.objects.restrict(user, "view")
        .filter(issue=issue)
        .aggregate(sent=Count("pk", filter=Q(result=EMAIL_RESULT_SENT)), total=Count("pk"))
    )
    if not counts["total"]:
        return None
    return {
        "sent": counts["sent"],
        "other": counts["total"] - counts["sent"],
        "url": f"{reverse('plugins:nautobot_workflow_engine:issuedelivery_list')}?issue={issue.pk}",
    }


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
        revisions = (
            list(instance.workflow.revisions.order_by("-number")[:50]) if instance.workflow_id is not None else []
        )
        fixed_rev = (
            next((rev for rev in revisions if rev.number == instance.fixed_in_revision), None)
            if instance.fixed_in_revision
            else None
        )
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
                "issue_can_link_fix": issue_rules.can_link_fix(request.user, instance),
                "issue_revisions": revisions,
                "issue_fixed_revision_obj": fixed_rev,
                "issue_reporter_notice": issue_rules.issue_reporter_notice(instance),
                "issue_emails": _email_summary(request.user, instance),
                "issue_can_replay_pack": issue_replay.can_see_replay_pack(instance, request.user),
                "issue_debug_rerun_blocker": issue_replay.debug_rerun_blocker(instance, request.user),
                "issue_debug_reruns": instance.debug_reruns.select_related("requested_by").order_by("-started")[:10],
                "issue_approval_required": bool(getattr(instance.workflow, "approval_required", False)),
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

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="link-fix",
        url_name="link_fix",
        custom_view_base_action="view",
    )
    def link_fix(self, request, pk=None):
        """Link a workflow revision as the fix for this issue. Never auto-resolves."""
        issue = get_object_or_404(WorkflowIssue.objects.restrict(request.user, "view"), pk=pk)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not issue_rules.can_link_fix(request.user, issue):
            messages.error(request, "You need Triage issues or to be a workflow owner to link a fix.")
            return redirect(issue.get_absolute_url())
        revision_value = request.POST.get("revision", "")
        note = request.POST.get("note", "")
        try:
            outcome = issue_rules.link_fix(issue, revision_value, request.user, note=note)
        except issue_rules.LinkFixError as exc:
            messages.error(request, exc.message)
        else:
            rev = outcome["revision"]
            if outcome["changed"]:
                messages.success(
                    request,
                    f"Linked revision r{rev.number} to {issue.reference}. "
                    "The issue stays open until someone verifies the fix and resolves it.",
                )
            else:
                messages.info(request, f"Revision r{rev.number} is already linked to {issue.reference}.")
        return redirect(issue.get_absolute_url())

    @action(
        detail=True,
        methods=["get"],
        url_path="replay-pack",
        url_name="replay_pack",
        custom_view_base_action="view",
    )
    def replay_pack(self, request, pk=None):
        """Download the issue's replay pack as a JSON file."""
        issue = get_object_or_404(WorkflowIssue.objects.restrict(request.user, "view"), pk=pk)
        if not issue_replay.can_see_replay_pack(issue, request.user):
            messages.error(request, "You need the “View debug logs” permission to download the replay pack.")
            return redirect(issue.get_absolute_url())
        pack = issue_replay.build_replay_pack(issue, request.user, request=request)
        response = HttpResponse(issue_replay.replay_pack_json(pack), content_type="application/json; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{issue.reference}-replay-pack.json"'
        return response

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="debug-rerun",
        url_name="debug_rerun",
        custom_view_base_action="view",
    )
    def debug_rerun(self, request, pk=None):
        """Start a real debug re-run from the issue page (POST only), then open the new run."""
        issue = get_object_or_404(WorkflowIssue.objects.restrict(request.user, "view"), pk=pk)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        try:
            run = issue_replay.start_debug_rerun(issue, request.user)
        except issue_replay.DebugRerunError as exc:
            messages.error(request, exc.message)
            return redirect(issue.get_absolute_url())
        note = " Approval was skipped for this debug re-run." if run.approval_bypassed else ""
        messages.success(request, f"Started debug re-run of {issue.reference} with verbose Debug Log.{note}")
        return redirect(run.get_absolute_url())
