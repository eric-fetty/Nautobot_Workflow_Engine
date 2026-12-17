"""Issues & Feedback email pages: email channels, the email log, and the Settings page's test email.

Like the rest of the feature, the pages answer 404 while Issues & Feedback is off. Channels need the
Issue email channel permissions and the log needs view on Issue delivery; superusers have both.
"""

from django import forms
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from nautobot.apps.forms import BootstrapMixin, StaticSelect2Multiple
from nautobot.apps.views import (
    AdminRequiredMixin,
    GenericView,
    ObjectBulkDestroyViewMixin,
    ObjectChangeLogViewMixin,
    ObjectDestroyViewMixin,
    ObjectDetailViewMixin,
    ObjectEditViewMixin,
    ObjectListViewMixin,
)
from rest_framework.decorators import action

from . import issue_email
from .filters import IssueDeliveryFilterSet, IssueEmailChannelFilterSet
from .forms import IssueEmailChannelForm
from .models import (
    EMAIL_DELIVERY_EVENT_CHOICES,
    EMAIL_EVENT_CHOICES,
    EMAIL_RESULT_CHOICES,
    IssueDelivery,
    IssueEmailChannel,
)
from .settings_helpers import issue_email_channel_name, issues_enabled
from .tables import IssueDeliveryTable, IssueEmailChannelTable
from .views import EMAIL_TEST_RESULT_SESSION_KEY, EMAIL_TEST_TO_SESSION_KEY


def _off_response(request):
    """The feature is off: admins see where to turn it on, everyone else a plain 404."""
    if getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False):
        return render(request, "nautobot_workflow_engine/issues_off.html", status=404)
    raise Http404("Issues & Feedback is turned off.")


class IssueEmailChannelFilterForm(BootstrapMixin, forms.Form):
    """Filter drawer for the channel list."""

    model = IssueEmailChannel
    q = forms.CharField(required=False, label="Search")
    enabled = forms.NullBooleanField(
        required=False, label="Turned on", widget=forms.Select(choices=[("", "Any"), ("true", "Yes"), ("false", "No")])
    )


class IssueDeliveryFilterForm(BootstrapMixin, forms.Form):
    """Filter drawer for the email log."""

    model = IssueDelivery
    q = forms.CharField(required=False, label="Search")
    result = forms.MultipleChoiceField(required=False, choices=EMAIL_RESULT_CHOICES, widget=StaticSelect2Multiple())
    event = forms.MultipleChoiceField(
        required=False, choices=EMAIL_DELIVERY_EVENT_CHOICES, widget=StaticSelect2Multiple()
    )


class IssueEmailChannelUIViewSet(  # pylint: disable=abstract-method
    ObjectListViewMixin,
    ObjectDetailViewMixin,
    ObjectEditViewMixin,
    ObjectDestroyViewMixin,
    ObjectBulkDestroyViewMixin,
    ObjectChangeLogViewMixin,
):
    """Issue email channels, linked from the Settings page."""

    queryset = IssueEmailChannel.objects.select_related("secrets_group")
    filterset_class = IssueEmailChannelFilterSet
    filterset_form_class = IssueEmailChannelFilterForm
    table_class = IssueEmailChannelTable
    form_class = IssueEmailChannelForm
    action_buttons = ("add",)

    def dispatch(self, request, *args, **kwargs):
        """404 while the feature is off."""
        if not issues_enabled():
            return _off_response(request)
        return super().dispatch(request, *args, **kwargs)

    def get_serializer_class(self):
        """The REST serializer (Nautobot uses it for the data and export views)."""
        from .api.email import IssueEmailChannelSerializer

        return IssueEmailChannelSerializer

    def get_extra_context(self, request, instance=None):
        """Whether this channel is the one in use, its events in words, and its recent emails."""
        context = super().get_extra_context(request, instance)
        if instance is None or self.action != "retrieve":
            return context
        labels = dict(EMAIL_EVENT_CHOICES)
        context.update(
            {
                "channel_in_use": issue_email_channel_name() == instance.name,
                "channel_events": [labels.get(event, event) for event in instance.events or []],
                "channel_can_test": request.user.has_perm(
                    "nautobot_workflow_engine.change_issueemailchannel", instance
                ),
                "channel_recent": IssueDelivery.objects.filter(channel_name=instance.name).select_related("issue")[:10]
                if request.user.has_perm("nautobot_workflow_engine.view_issuedelivery")
                else None,
                "settings_url": reverse("plugins:nautobot_workflow_engine:config"),
                "email_test_result": request.session.pop(EMAIL_TEST_RESULT_SESSION_KEY, None),
                "email_test_to": request.session.pop(EMAIL_TEST_TO_SESSION_KEY, None),
            }
        )
        return context

    @action(
        detail=True,
        # GET is listed so a GET reaches this action and gets a 405 instead of the edit form.
        methods=["get", "post"],
        url_path="test",
        url_name="test",
        custom_view_base_action="change",
    )
    def test(self, request, pk=None):
        """Send a test email through this channel to the address given (yours by default), then go back."""
        channel = get_object_or_404(IssueEmailChannel.objects.restrict(request.user, "change"), pk=pk)
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        to, error = issue_email.test_recipient(request.POST, request.user)
        if error:
            ok, detail = False, error
        else:
            ok, detail = issue_email.send_test(to, channel=channel, user=request.user)
        request.session[EMAIL_TEST_RESULT_SESSION_KEY] = {"ok": ok, "detail": detail}
        if "to" in request.POST:
            request.session[EMAIL_TEST_TO_SESSION_KEY] = (request.POST.get("to") or "").strip()[:254]
        return redirect(channel.get_absolute_url())


class IssueDeliveryUIViewSet(ObjectListViewMixin):  # pylint: disable=abstract-method
    """The issue email log: every email sent, failed, held back or not sent."""

    queryset = IssueDelivery.objects.select_related("issue", "user")
    filterset_class = IssueDeliveryFilterSet
    filterset_form_class = IssueDeliveryFilterForm
    table_class = IssueDeliveryTable
    action_buttons = ("export",)

    def dispatch(self, request, *args, **kwargs):
        """404 while the feature is off."""
        if not issues_enabled():
            return _off_response(request)
        return super().dispatch(request, *args, **kwargs)

    def get_serializer_class(self):
        """The REST serializer (Nautobot uses it for the export view)."""
        from .api.email import IssueDeliverySerializer

        return IssueDeliverySerializer


class IssueEmailTestView(AdminRequiredMixin, GenericView):
    """The Settings page's "Send a test email": uses the saved channel, sends to the address given (yours by default)."""

    def get(self, request):
        """Only POST sends."""
        return HttpResponseNotAllowed(["POST"])

    def post(self, request):
        """Send, then go back to the Settings page with the result."""
        back = f"{reverse('plugins:nautobot_workflow_engine:config')}?tab=email"
        to, error = issue_email.test_recipient(request.POST, request.user)
        if error:
            ok, detail = False, error
        else:
            ok, detail = issue_email.send_test(to, use_setting=True, user=request.user)
        request.session[EMAIL_TEST_RESULT_SESSION_KEY] = {"ok": ok, "detail": detail}
        if "to" in request.POST:
            request.session[EMAIL_TEST_TO_SESSION_KEY] = (request.POST.get("to") or "").strip()[:254]
        return redirect(back)
