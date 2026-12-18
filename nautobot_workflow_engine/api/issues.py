"""REST API for Issues & Feedback: list, report, triage, comments, the agent bundle and its schema.

Every endpoint answers 404 while the feature is off. Evidence (inputs, log lines, step, error)
is never taken from the request: those fields are read-only and filled by the engine.
"""

import uuid

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from nautobot.apps.api import ModelViewSet, ValidatedModelSerializer
from rest_framework import serializers, status
from rest_framework.exceptions import MethodNotAllowed, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from nautobot_workflow_engine import issue_email, issue_evidence, issue_replay, redaction
from nautobot_workflow_engine import issues as issue_rules
from nautobot_workflow_engine.filters import WorkflowIssueFilterSet
from nautobot_workflow_engine.models import (
    EMAIL_EVENT_NEW_REPORT,
    ISSUE_KIND_PROBLEM,
    ISSUE_SEVERITY_CHOICES,
    ISSUE_STATUS_CHOICES,
    ISSUE_STATUS_DUPLICATE,
    IssueComment,
    Workflow,
    WorkflowIssue,
    WorkflowRun,
)
from nautobot_workflow_engine.settings_helpers import issues_enabled

User = get_user_model()

EVIDENCE_FIELDS = (
    "inputs",
    "step_name",
    "phase",
    "error_type",
    "fingerprint",
    "occurrence_count",
    "first_seen",
    "last_seen",
    "revision_number",
    "log_source",
    "log_first_line",
    "log_last_line",
    "log_excerpt_snapshot",
)


def _require_enabled():
    if not issues_enabled():
        raise NotFound("Issues & Feedback is turned off. An administrator can turn it on on the Settings page.")


class IssueCommentSerializer(serializers.ModelSerializer):
    """A timeline entry. ``agent_name`` is set when an AI agent posted it."""

    author = serializers.SlugRelatedField(slug_field="username", read_only=True)
    body = serializers.SerializerMethodField()

    class Meta:
        """Serializer options."""

        model = IssueComment
        fields = ["id", "created", "author", "agent_name", "kind", "body"]
        read_only_fields = fields

    def get_body(self, obj):
        """Redacted again on output."""
        return redaction.redact_text(obj.body)


class WorkflowIssueSerializer(ValidatedModelSerializer):
    """An issue. People and agents may set the report fields when creating; everything else is read-only."""

    url = serializers.HyperlinkedIdentityField(
        view_name="plugins-api:nautobot_workflow_engine-api:workflowissue-detail"
    )
    reference = serializers.CharField(read_only=True)
    workflow = serializers.SlugRelatedField(
        slug_field="key", queryset=Workflow.objects.all(), required=False, allow_null=True
    )
    run = serializers.PrimaryKeyRelatedField(
        queryset=WorkflowRun.objects.all(), required=False, allow_null=True, write_only=True
    )
    # Runs have no REST endpoint of their own, so Nautobot's default link for a relation can't be built.
    first_run = serializers.PrimaryKeyRelatedField(read_only=True)
    last_run = serializers.PrimaryKeyRelatedField(read_only=True)
    reporter = serializers.SlugRelatedField(slug_field="username", read_only=True)
    assignee = serializers.SlugRelatedField(slug_field="username", read_only=True)
    resolved_by = serializers.SlugRelatedField(slug_field="username", read_only=True)
    duplicate_of = serializers.SerializerMethodField()
    inputs = serializers.SerializerMethodField()
    bundle_url = serializers.SerializerMethodField()
    comment_count = serializers.SerializerMethodField()

    class Meta:
        """Serializer options."""

        model = WorkflowIssue
        fields = [
            "id",
            "url",
            "display",
            "reference",
            "number",
            "kind",
            "status",
            "severity",
            "title",
            "description",
            "expected",
            "actual",
            "workflow",
            "workflow_key",
            "workflow_name",
            "revision_number",
            "run",
            "first_run",
            "last_run",
            "step_name",
            "phase",
            "error_type",
            "fingerprint",
            "occurrence_count",
            "first_seen",
            "last_seen",
            "reporter",
            "assignee",
            "duplicate_of",
            "fixed_in_revision",
            "acknowledged_at",
            "resolved_at",
            "resolved_by",
            "inputs",
            "log_source",
            "log_first_line",
            "log_last_line",
            "comment_count",
            "bundle_url",
            "created",
            "last_updated",
        ]
        read_only_fields = [
            "number",
            "status",
            "workflow_key",
            "workflow_name",
            "revision_number",
            "first_run",
            "last_run",
            "step_name",
            "phase",
            "error_type",
            "fingerprint",
            "occurrence_count",
            "first_seen",
            "last_seen",
            "fixed_in_revision",
            "acknowledged_at",
            "resolved_at",
            "log_source",
            "log_first_line",
            "log_last_line",
        ]
        extra_kwargs = {
            "title": {
                "error_messages": {
                    "blank": "Give the issue a short title, for example “VLAN step fails for site DAL1”."
                }
            },
        }

    def get_duplicate_of(self, obj):
        """WFI-<number> of the issue this one duplicates."""
        return obj.duplicate_of.reference if obj.duplicate_of_id else None

    def get_inputs(self, obj):
        """Inputs, redacted again on output."""
        return redaction.redact_value(
            obj.inputs or {},
            extra_secret_keys=redaction.sensitive_input_keys(issue=obj),
        )

    def get_bundle_url(self, obj):
        """The agent-ready bundle for this issue."""
        from django.urls import reverse

        url = reverse("plugins-api:nautobot_workflow_engine-api:workflowissue-bundle", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request is not None else url

    def get_comment_count(self, obj):
        """Number of timeline entries."""
        return obj.comments.count()

    def __init__(self, *args, **kwargs):
        """Limit the workflow and run choices to what the person may view."""
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            self.fields["workflow"].queryset = Workflow.objects.restrict(user, "view")
            self.fields["run"].queryset = WorkflowRun.objects.restrict(user, "view")

    def validate_kind(self, value):
        """Only kinds a person may report."""
        allowed = issue_rules.reportable_kinds()
        if value not in allowed:
            raise serializers.ValidationError(
                f"“{value}” can't be reported. Use one of: {', '.join(allowed)}. Failed-run issues are created by the engine."
            )
        return value

    def validate(self, attrs):
        """Cap free text, take the workflow from the run, then run model validation."""
        for name in ("description", "expected", "actual"):
            if len(attrs.get(name) or "") > issue_rules.MAX_FREE_TEXT:
                raise ValidationError({name: f"Keep this under {issue_rules.MAX_FREE_TEXT} characters."})
        run = attrs.pop("run", None)
        if run is not None:
            if attrs.get("workflow") and attrs["workflow"].pk != run.workflow_id:
                raise ValidationError(
                    {"run": "That run belongs to a different workflow. Leave out workflow, or pick a run of it."}
                )
            attrs["workflow"] = run.workflow
            # The server records the evidence from the run; nothing the caller sent is used for it.
            request = self.context.get("request")
            attrs.update(issue_evidence.capture(run, getattr(request, "user", None)))
        return super().validate(attrs)

    def create(self, validated_data):
        """Record the reporter. Redact what they typed. Stop a flood of reports from one person."""
        request = self.context.get("request")
        if request is not None and request.user.is_authenticated:
            try:
                issue_evidence.check_report_limit(request.user)
            except issue_evidence.ReportLimitReached as exc:
                raise Throttled(detail=str(exc)) from exc
        validated_data.setdefault("kind", ISSUE_KIND_PROBLEM)
        for name in ("title", "description", "expected", "actual"):
            if name in validated_data:
                validated_data[name] = redaction.redact_text(validated_data[name])
        if request is not None and request.user.is_authenticated:
            validated_data["reporter"] = request.user
        issue = super().create(validated_data)
        issue_email.notify(issue, EMAIL_EVENT_NEW_REPORT, actor=getattr(request, "user", None))
        return issue


class IssueTriageSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """PATCH body for triage. Anything else is refused with the field named."""

    status = serializers.ChoiceField(choices=ISSUE_STATUS_CHOICES, required=False)
    severity = serializers.ChoiceField(choices=ISSUE_SEVERITY_CHOICES, required=False)
    assignee = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    duplicate_of = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    agent_name = serializers.CharField(required=False, allow_blank=True, max_length=100)

    def validate(self, attrs):
        """Refuse unknown fields; resolve the assignee and duplicate."""
        unknown = sorted(set(self.initial_data) - set(self.fields))
        if unknown:
            raise ValidationError(
                {
                    name: "This field can't be changed. Triage can change status, severity, assignee and duplicate_of; "
                    "evidence is captured by the server."
                    for name in unknown
                }
            )
        if "assignee" in attrs:
            name = attrs["assignee"]
            if name:
                user = User.objects.filter(username=name).first()
                if user is None:
                    raise ValidationError(
                        {"assignee": f"No user is called “{name}”. Use a username, or null to unassign."}
                    )
                attrs["assignee"] = user
            else:
                attrs["assignee"] = None
        if "duplicate_of" in attrs:
            attrs["duplicate_of"] = _find_issue(attrs["duplicate_of"], self.context["issue"], self.context["user"])
        if attrs.get("status") == ISSUE_STATUS_DUPLICATE and not (
            attrs.get("duplicate_of") or self.context["issue"].duplicate_of_id
        ):
            raise ValidationError({"duplicate_of": 'Say which issue this duplicates, for example "WFI-12".'})
        return attrs


def _find_issue(text, issue, user):
    """An issue from WFI-<n>, <n> or an id, that ``user`` can see and isn't ``issue`` itself."""
    if not text:
        return None
    value = str(text).strip()
    queryset = WorkflowIssue.objects.restrict(user, "view")
    found = None
    number = value.upper().removeprefix("WFI-")
    if number.isdigit():
        found = queryset.filter(number=int(number)).first()
    else:
        try:
            found = queryset.filter(pk=uuid.UUID(value)).first()
        except ValueError:
            found = None
    if found is None:
        raise ValidationError(
            {"duplicate_of": f"No issue “{value}” that you can see. Use WFI-<number> or the issue id."}
        )
    if found.pk == issue.pk:
        raise ValidationError({"duplicate_of": "An issue can't duplicate itself."})
    return found


class WorkflowIssueViewSet(ModelViewSet):
    """List and report issues (Report issues or View issues), triage them with PATCH (Triage issues)."""

    queryset = WorkflowIssue.objects.select_related(
        "workflow", "reporter", "assignee", "resolved_by", "duplicate_of", "first_run", "last_run"
    )
    serializer_class = WorkflowIssueSerializer
    filterset_class = WorkflowIssueFilterSet
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def initial(self, request, *args, **kwargs):
        """404 while the feature is off."""
        super().initial(request, *args, **kwargs)
        _require_enabled()

    def bulk_update(self, request, *args, **kwargs):
        """Issues are triaged one at a time, so each change is recorded on its timeline."""
        raise MethodNotAllowed(request.method, detail="Triage issues one at a time with PATCH /issues/<id>/.")

    def bulk_partial_update(self, request, *args, **kwargs):
        """See bulk_update."""
        raise MethodNotAllowed(request.method, detail="Triage issues one at a time with PATCH /issues/<id>/.")

    @extend_schema(request=IssueTriageSerializer, responses=WorkflowIssueSerializer)
    def partial_update(self, request, *args, **kwargs):
        """Change status, severity, assignee or duplicate_of. Each change is added to the timeline."""
        issue = self.get_object()
        serializer = IssueTriageSerializer(data=request.data, context={"issue": issue, "user": request.user})
        serializer.is_valid(raise_exception=True)
        changes = dict(serializer.validated_data)
        agent_name = changes.pop("agent_name", "")
        issue_rules.apply_triage(issue, changes, request.user, agent_name=agent_name)
        issue.refresh_from_db()
        return Response(WorkflowIssueSerializer(issue, context=self.get_serializer_context()).data)

    def update(self, request, *args, **kwargs):
        """PUT isn't offered; PATCH only the triage fields."""
        if not kwargs.get("partial"):
            raise MethodNotAllowed(request.method, detail="Use PATCH with the triage fields.")
        return self.partial_update(request, *args, **kwargs)


def _visible_issue(request, pk):
    _require_enabled()
    issue = WorkflowIssue.objects.restrict(request.user, "view").filter(pk=pk).first()
    if issue is None:
        raise NotFound("No such issue, or you can't see it.")
    return issue


class _AnyFormatNegotiation(BaseContentNegotiation):
    """Let ``?format=md`` reach the view instead of DRF's renderer lookup."""

    def select_parser(self, request, parsers):
        """The first parser (JSON)."""
        return parsers[0] if parsers else None

    def select_renderer(self, request, renderers, format_suffix=None):
        """Always JSON; the view returns Markdown itself."""
        renderer = JSONRenderer()
        return renderer, renderer.media_type


class IssueBundleView(APIView):
    """The agent-ready bundle of one issue, as JSON (default) or Markdown (``?format=md``)."""

    permission_classes = [IsAuthenticated]
    content_negotiation_class = _AnyFormatNegotiation

    @extend_schema(
        parameters=[
            OpenApiParameter("format", OpenApiTypes.STR, enum=["json", "md"], description="json (default) or md")
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request, pk):
        """Everything a person or agent needs to work on the issue, redacted."""
        issue = _visible_issue(request, pk)
        bundle = issue_rules.build_bundle(issue, request.user, request=request)
        wanted = (request.query_params.get("format") or "json").lower()
        if wanted in ("md", "markdown"):
            response = HttpResponse(issue_rules.bundle_markdown(bundle), content_type="text/markdown; charset=utf-8")
            response["Content-Disposition"] = f'inline; filename="{issue.reference}.md"'
            return response
        if wanted != "json":
            raise ValidationError({"format": "Use json or md."})
        return Response(bundle)


class IssueCommentsView(APIView):
    """GET the timeline of an issue, or POST a comment."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses=IssueCommentSerializer(many=True))
    def get(self, request, pk):
        """The issue's comments and status changes, oldest first."""
        issue = _visible_issue(request, pk)
        return Response(IssueCommentSerializer(issue.comments.select_related("author"), many=True).data)

    @extend_schema(request=OpenApiTypes.OBJECT, responses={201: IssueCommentSerializer})
    def post(self, request, pk):
        """Add a comment: ``{"body": "...", "agent_name": "optional"}``."""
        issue = _visible_issue(request, pk)
        if not issue_rules.can_comment(request.user, issue):
            raise PermissionDenied("You need Triage issues (or to be the reporter) to comment on this issue.")
        data = request.data if isinstance(request.data, dict) else {}
        unknown = sorted(set(data) - {"body", "agent_name"})
        if unknown:
            raise ValidationError(
                {name: "Unknown field. A comment takes body and, for agents, agent_name." for name in unknown}
            )
        body = str(data.get("body") or "").strip()
        if not body:
            raise ValidationError({"body": "Write the comment in body."})
        if len(body) > issue_rules.MAX_FREE_TEXT:
            raise ValidationError({"body": f"Keep comments under {issue_rules.MAX_FREE_TEXT} characters."})
        agent_name = str(data.get("agent_name") or "").strip()
        if len(agent_name) > 100:
            raise ValidationError({"agent_name": "Keep the agent name under 100 characters."})
        comment = issue_rules.add_comment(issue, request.user, body, agent_name=agent_name)
        return Response(IssueCommentSerializer(comment).data, status=status.HTTP_201_CREATED)


class IssueLinkFixView(APIView):
    """POST a fixing workflow revision for an issue. Never auto-resolves the issue."""

    permission_classes = [IsAuthenticated]

    @extend_schema(request=OpenApiTypes.OBJECT, responses={200: WorkflowIssueSerializer})
    def post(self, request, pk):
        """Link a workflow revision: revision (number or UUID), optional note and agent_name."""
        issue = _visible_issue(request, pk)
        if not issue_rules.can_link_fix(request.user, issue):
            raise PermissionDenied(
                "You need Triage issues or to be an owner of this workflow to link a fixing revision."
            )
        data = request.data if isinstance(request.data, dict) else {}
        unknown = sorted(set(data) - {"revision", "note", "agent_name"})
        if unknown:
            raise ValidationError(
                {
                    name: "Unknown field. Link a fix with revision (number or UUID), and optional note and agent_name."
                    for name in unknown
                }
            )
        if "revision" not in data:
            raise ValidationError(
                {"revision": "Provide the workflow revision number (for example 4) or revision UUID that fixes this."}
            )
        note = str(data.get("note") or "").strip()
        if len(note) > issue_rules.MAX_FIX_NOTE:
            raise ValidationError({"note": f"Keep notes under {issue_rules.MAX_FIX_NOTE} characters."})
        agent_name = str(data.get("agent_name") or "").strip()
        if len(agent_name) > 100:
            raise ValidationError({"agent_name": "Keep the agent name under 100 characters."})
        try:
            issue_rules.link_fix(issue, data.get("revision"), request.user, agent_name=agent_name, note=note)
        except issue_rules.LinkFixError as exc:
            raise ValidationError({exc.field: exc.message}) from exc
        issue.refresh_from_db()
        return Response(WorkflowIssueSerializer(issue, context={"request": request}).data)


class IssueReplayPackView(APIView):
    """GET the replay pack of one issue (JSON). With download=1 it is sent as a file."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[OpenApiParameter("download", OpenApiTypes.BOOL, description="1 to download as a file")],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request, pk):
        """The workflow revision and definition, redacted inputs, log excerpt, traceback, expected and actual."""
        issue = _visible_issue(request, pk)
        if not issue_replay.can_see_replay_pack(issue, request.user):
            raise PermissionDenied("You need the “View debug logs” permission to download the replay pack.")
        pack = issue_replay.build_replay_pack(issue, request.user, request=request)
        if str(request.query_params.get("download") or "").lower() in ("1", "true", "yes"):
            response = HttpResponse(issue_replay.replay_pack_json(pack), content_type="application/json; charset=utf-8")
            response["Content-Disposition"] = f'attachment; filename="{issue.reference}-replay-pack.json"'
            return response
        return Response(pack)


class IssueDebugRerunView(APIView):
    """POST starts a real debug re-run of the issue's workflow with the original inputs."""

    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={201: OpenApiTypes.OBJECT})
    def post(self, request, pk):
        """Checks the run permission, View debug logs and the change freeze; skips approval."""
        issue = _visible_issue(request, pk)
        try:
            run = issue_replay.start_debug_rerun(issue, request.user)
        except issue_replay.DebugRerunError as exc:
            return Response({"detail": exc.message}, status=exc.status)
        return Response(
            {
                "run": str(run.pk),
                "status": run.status,
                "url": request.build_absolute_uri(run.get_absolute_url()),
                "issue": issue.reference,
                "rerun_of": str(run.rerun_of_id) if run.rerun_of_id else None,
                "revision": run.revision_number,
                "debug_logging": run.debug_logging,
                "approval_bypassed": run.approval_bypassed,
            },
            status=status.HTTP_201_CREATED,
        )


class IssueSchemaView(APIView):
    """JSON Schema of the bundle and of the report, triage and comment bodies."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        """Schemas for agents. ``?document=bundle|report|triage|comment`` returns one."""
        _require_enabled()
        schemas = issue_rules.bundle_schema()
        document = request.query_params.get("document")
        if document:
            if document not in schemas:
                raise ValidationError({"document": f"Use one of: {', '.join(schemas)}."})
            return Response(schemas[document])
        return Response(schemas)


__all__ = (
    "IssueBundleView",
    "IssueCommentsView",
    "IssueDebugRerunView",
    "IssueLinkFixView",
    "IssueReplayPackView",
    "IssueSchemaView",
    "WorkflowIssueViewSet",
)
