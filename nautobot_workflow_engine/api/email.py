"""REST API for Issues & Feedback email: channels (admin CRUD and a test send) and the email log (read only)."""

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, inline_serializer
from nautobot.apps.api import ModelViewSet, ValidatedModelSerializer
from nautobot.extras.models import SecretsGroup
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from nautobot_workflow_engine import issue_email
from nautobot_workflow_engine.filters import IssueDeliveryFilterSet, IssueEmailChannelFilterSet
from nautobot_workflow_engine.models import EMAIL_EVENT_CHOICES, IssueDelivery, IssueEmailChannel
from nautobot_workflow_engine.settings_helpers import issues_enabled


def _require_enabled():
    if not issues_enabled():
        raise NotFound("Issues & Feedback is turned off. An administrator can turn it on on the Settings page.")


class IssueEmailChannelSerializer(ValidatedModelSerializer):
    """An SMTP server for issue email. The sign-in is a Secrets Group id, never a password."""

    url = serializers.HyperlinkedIdentityField(
        view_name="plugins-api:nautobot_workflow_engine-api:issueemailchannel-detail"
    )
    secrets_group = serializers.PrimaryKeyRelatedField(
        queryset=SecretsGroup.objects.all(), required=False, allow_null=True
    )
    events = serializers.ListField(
        child=serializers.ChoiceField(choices=EMAIL_EVENT_CHOICES),
        required=False,
        help_text="Events this channel sends. Empty or missing sends all of them.",
    )

    class Meta:
        """Serializer options."""

        model = IssueEmailChannel
        fields = [
            "id",
            "url",
            "display",
            "name",
            "description",
            "enabled",
            "host",
            "port",
            "security",
            "verify_tls",
            "from_address",
            "secrets_group",
            "timeout_seconds",
            "events",
            "min_severity",
            "created",
            "last_updated",
        ]

    def validate_port(self, value):
        """A TCP port."""
        if not 1 <= value <= 65535:
            raise serializers.ValidationError("Use a port between 1 and 65535, for example 587 for STARTTLS.")
        return value

    def validate_timeout_seconds(self, value):
        """Between 1 and 60 seconds."""
        if not 1 <= value <= 60:
            raise serializers.ValidationError("Use a timeout between 1 and 60 seconds.")
        return value

    def validate_host(self, value):
        """A host name only."""
        value = str(value or "").strip()
        if not value or "://" in value or "/" in value or " " in value:
            raise serializers.ValidationError(
                "Give the server name only, for example smtp.example.com; set port separately."
            )
        return value

    def validate_events(self, value):
        """Known events, in a fixed order, without repeats."""
        chosen = set(value or [])
        return [event for event, _label in EMAIL_EVENT_CHOICES if event in chosen]


class IssueEmailChannelViewSet(ModelViewSet):
    """Email channels for Issues & Feedback (permissions on Issue email channel; superusers have them)."""

    queryset = IssueEmailChannel.objects.select_related("secrets_group")
    serializer_class = IssueEmailChannelSerializer
    filterset_class = IssueEmailChannelFilterSet

    def initial(self, request, *args, **kwargs):
        """404 while the feature is off."""
        super().initial(request, *args, **kwargs)
        _require_enabled()


class IssueDeliverySerializer(ValidatedModelSerializer):
    """One issue email: sent, failed, held back or not sent. Read only."""

    url = serializers.HyperlinkedIdentityField(
        view_name="plugins-api:nautobot_workflow_engine-api:issuedelivery-detail"
    )
    issue_reference = serializers.SerializerMethodField()

    class Meta:
        """Serializer options."""

        model = IssueDelivery
        fields = [
            "id",
            "url",
            "display",
            "created",
            "issue",
            "issue_reference",
            "event",
            "user",
            "recipient",
            "channel_name",
            "result",
            "subject",
            "error",
        ]
        read_only_fields = fields

    def get_issue_reference(self, obj) -> str:
        """WFI-42, or empty for a test email."""
        return obj.issue.reference if obj.issue_id else ""


class IssueDeliveryViewSet(ModelViewSet):
    """The issue email log (view permission on Issue delivery). Read only."""

    queryset = IssueDelivery.objects.select_related("issue", "user")
    serializer_class = IssueDeliverySerializer
    filterset_class = IssueDeliveryFilterSet
    http_method_names = ["get", "head", "options"]

    def initial(self, request, *args, **kwargs):
        """404 while the feature is off."""
        super().initial(request, *args, **kwargs)
        _require_enabled()


class IssueEmailChannelTestView(APIView):
    """POST: send a test email through one channel (change permission on that channel)."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=inline_serializer(
            "IssueEmailChannelTestRequest",
            {"to": serializers.EmailField(required=False), "recipient": serializers.EmailField(required=False)},
        ),
        responses=inline_serializer(
            "IssueEmailChannelTestResult", {"ok": serializers.BooleanField(), "detail": serializers.CharField()}
        ),
    )
    def post(self, request, pk):
        """Send to "to" (or "recipient"), or to your own address. 200 with ok true or false; the attempt is in the email log."""
        _require_enabled()
        channel = get_object_or_404(IssueEmailChannel.objects.restrict(request.user, "change"), pk=pk)
        data = request.data if hasattr(request.data, "get") else {}
        to, error = issue_email.test_recipient(data, request.user)
        if error:
            key = "recipient" if "recipient" in data and "to" not in data else "to"
            raise serializers.ValidationError({key: [error]})
        ok, detail = issue_email.send_test(to, channel=channel, user=request.user)
        return Response({"ok": ok, "detail": detail})
