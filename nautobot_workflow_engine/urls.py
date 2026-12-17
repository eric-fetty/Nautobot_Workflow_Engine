"""URL configuration for the workflow engine plugin."""

from django.templatetags.static import static
from django.urls import include, path
from django.views.generic import RedirectView
from nautobot.apps.urls import NautobotUIViewSetRouter

from . import email_views, freeze_views, issue_views, views

app_name = "nautobot_workflow_engine"

# Create router and register WorkflowUIViewSet
router = NautobotUIViewSetRouter()
router.register("workflow", views.WorkflowUIViewSet)
router.register("change-freezes", freeze_views.ChangeFreezeUIViewSet)
router.register("issues", issue_views.WorkflowIssueUIViewSet)
router.register("issue-email-channels", email_views.IssueEmailChannelUIViewSet)
router.register("issue-email-log", email_views.IssueDeliveryUIViewSet)

urlpatterns = [
    # Old address of the Settings page, kept so bookmarks still work.
    path("config/", RedirectView.as_view(pattern_name="plugins:nautobot_workflow_engine:config"), name="config_legacy"),
    # Before the router, so "report" isn't read as an issue id.
    path("issues/report/", issue_views.ReportProblemView.as_view(), name="workflowissue_report"),
    path("settings/issue-email-test/", email_views.IssueEmailTestView.as_view(), name="issue_email_test"),
    # "workflow_catalog" resolves first: Nautobot maps a view name's "workflow_" prefix to the Workflow
    # model, which the header search's live results need on this page. Links keep using workflows_list.
    path("workflows_list/", views.WorkflowListView.as_view(), name="workflow_catalog"),
    path("workflows_list/", views.WorkflowListView.as_view(), name="workflows_list"),
    path("workflows/builder/", views.WorkflowBuilderView.as_view(), name="workflow_builder_create"),
    path("workflows/builder/yaml/", views.WorkflowBuilderYamlView.as_view(), name="workflow_builder_yaml"),
    path("workflows/<slug:key>/builder/", views.WorkflowBuilderView.as_view(), name="workflow_builder_edit"),
    path(
        "workflows/<slug:key>/builder/duplicate/",
        views.WorkflowDuplicateView.as_view(),
        name="workflow_builder_duplicate",
    ),
    path("workflows/<slug:key>/launch/", views.WorkflowRunCreateView.as_view(), name="workflow_launch"),
    path("workflows/<slug:key>/inputs/<slug:child>/options/", views.InputOptionsView.as_view(), name="input_options"),
    # Nautobot's standard list-route name for WorkflowRun comes first, so resolving /runs/ gives it.
    # Core maps that name to the model for the header search scope ("in: Run History"), live search
    # and global search. The older name stays for existing links and reverse() calls.
    path("runs/", views.WorkflowRunListView.as_view(), name="workflowrun_list"),
    path("runs/", views.WorkflowRunListView.as_view(), name="workflow_run_list"),
    path("runs/<uuid:pk>/", views.WorkflowRunDetailView.as_view(), name="workflow_run"),
    path("runs/<uuid:pk>/progress/", views.WorkflowRunProgressView.as_view(), name="workflow_run_progress"),
    path("runs/<uuid:pk>/cancel/", views.WorkflowRunCancelView.as_view(), name="workflow_run_cancel"),
    path("settings/", views.WorkflowEngineSettingsView.as_view(), name="config"),
    path("settings/run-retention-preview/", views.RunRetentionPreviewView.as_view(), name="retention_preview"),
    path("reports/", views.WorkflowReportView.as_view(), name="workflow_report"),
    path("docs/", RedirectView.as_view(url=static("nautobot_workflow_engine/docs/index.html")), name="docs"),
    path("", include(router.urls)),
]
