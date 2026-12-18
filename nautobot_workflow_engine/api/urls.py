"""Builder API routes. Nautobot mounts this module at /api/plugins/workflow-engine/."""

from django.urls import path
from nautobot.apps.api import OrderedDefaultRouter

from .email import IssueDeliveryViewSet, IssueEmailChannelTestView, IssueEmailChannelViewSet
from .freezes import ChangeFreezePreviewView, ChangeFreezeStatusView, ChangeFreezeViewSet
from .issues import (
    IssueBundleView,
    IssueCommentsView,
    IssueDebugRerunView,
    IssueLinkFixView,
    IssueReplayPackView,
    IssueSchemaView,
    WorkflowIssueViewSet,
)
from .run_code import RunCodeUsedView
from .run_log import RunLogView
from .views import (
    BuilderContextView,
    BuilderDryRunView,
    BuilderFilterCountView,
    BuilderFilterFieldsView,
    BuilderLaunchPreviewView,
    BuilderRefactorView,
    BuilderRenderView,
    BuilderSchemaView,
    BuilderScriptCreateView,
    BuilderScriptPreviewView,
    BuilderValidateView,
    BuilderYamlApplyView,
    WorkflowViewSet,
)
from .webhooks import GitWebhookView

router = OrderedDefaultRouter()
router.register("workflows", WorkflowViewSet, basename="workflow")
router.register("change-freezes", ChangeFreezeViewSet)
router.register("issues", WorkflowIssueViewSet)
router.register("email-channels", IssueEmailChannelViewSet)
router.register("email-deliveries", IssueDeliveryViewSet)

workflow_draft = WorkflowViewSet.as_view({"put": "draft", "delete": "draft"})
workflow_publish = WorkflowViewSet.as_view({"post": "publish_revision"})
workflow_enable = WorkflowViewSet.as_view({"post": "enable"})
workflow_disable = WorkflowViewSet.as_view({"post": "disable"})
workflow_revisions = WorkflowViewSet.as_view({"get": "revisions"})
workflow_revision = WorkflowViewSet.as_view({"get": "revision_detail"})
workflow_diff = WorkflowViewSet.as_view({"get": "revision_diff"})
workflow_restore = WorkflowViewSet.as_view({"post": "revision_restore"})
workflow_duplicate = WorkflowViewSet.as_view({"post": "duplicate"})
workflow_refresh = WorkflowViewSet.as_view({"post": "git_refresh"})
workflow_load_git = WorkflowViewSet.as_view({"post": "load_git"})
workflow_owners = WorkflowViewSet.as_view({"get": "owners", "put": "owners"})
workflow_push = WorkflowViewSet.as_view({"post": "git_push"})
workflow_git_status = WorkflowViewSet.as_view({"get": "git_status"})
workflow_adopt = WorkflowViewSet.as_view({"post": "adopt"})
workflow_dry_run = WorkflowViewSet.as_view({"post": "dry_run"})
workflow_archive = WorkflowViewSet.as_view({"post": "archive"})
workflow_unarchive = WorkflowViewSet.as_view({"post": "unarchive"})

urlpatterns = [
    # Before the router, so "status" and "preview" aren't read as a freeze ID.
    path("change-freezes/status/", ChangeFreezeStatusView.as_view(), name="changefreeze-status"),
    path("change-freezes/preview/", ChangeFreezePreviewView.as_view(), name="changefreeze-preview"),
    path("issues/schema/", IssueSchemaView.as_view(), name="workflowissue-schema"),
    path("issues/<uuid:pk>/bundle/", IssueBundleView.as_view(), name="workflowissue-bundle"),
    path("issues/<uuid:pk>/comments/", IssueCommentsView.as_view(), name="workflowissue-comments"),
    path("issues/<uuid:pk>/link-fix/", IssueLinkFixView.as_view(), name="workflowissue-link-fix"),
    path("issues/<uuid:pk>/replay-pack/", IssueReplayPackView.as_view(), name="workflowissue-replay-pack"),
    path("issues/<uuid:pk>/debug-rerun/", IssueDebugRerunView.as_view(), name="workflowissue-debug-rerun"),
    path("email-channels/<uuid:pk>/test/", IssueEmailChannelTestView.as_view(), name="issueemailchannel-test"),
    path("runs/<uuid:pk>/code-used/", RunCodeUsedView.as_view(), name="workflowrun-code-used"),
    path("runs/<uuid:pk>/log/", RunLogView.as_view(), name="workflowrun-log"),
    path("git/webhook/<uuid:repository_id>/", GitWebhookView.as_view(), name="git-webhook"),
    path("builder/schema/", BuilderSchemaView.as_view(), name="builder-schema"),
    path("builder/context/", BuilderContextView.as_view(), name="builder-context"),
    path("builder/validate/", BuilderValidateView.as_view(), name="builder-validate"),
    path("builder/refactor/", BuilderRefactorView.as_view(), name="builder-refactor"),
    path("builder/launch-preview/", BuilderLaunchPreviewView.as_view(), name="builder-launch-preview"),
    path("builder/dry-run/", BuilderDryRunView.as_view(), name="builder-dry-run"),
    path("builder/render/", BuilderRenderView.as_view(), name="builder-render"),
    path("builder/yaml/", BuilderYamlApplyView.as_view(), name="builder-yaml-apply"),
    path("builder/script-preview/", BuilderScriptPreviewView.as_view(), name="builder-script-preview"),
    path("builder/scripts/", BuilderScriptCreateView.as_view(), name="builder-script-create"),
    path("builder/filter-count/", BuilderFilterCountView.as_view(), name="builder-filter-count"),
    path("builder/filter-fields/", BuilderFilterFieldsView.as_view(), name="builder-filter-fields"),
    path("workflows/<str:key>/dry-run/", workflow_dry_run, name="workflow-dry-run"),
    path("workflows/<str:key>/draft/", workflow_draft, name="workflow-draft"),
    path("workflows/<str:key>/publish/", workflow_publish, name="workflow-publish"),
    path("workflows/<str:key>/enable/", workflow_enable, name="workflow-enable"),
    path("workflows/<str:key>/disable/", workflow_disable, name="workflow-disable"),
    path("workflows/<str:key>/revisions/", workflow_revisions, name="workflow-revisions"),
    path("workflows/<str:key>/revisions/<int:number>/", workflow_revision, name="workflow-revision"),
    path("workflows/<str:key>/revisions/<int:number>/diff/", workflow_diff, name="workflow-revision-diff"),
    path("workflows/<str:key>/revisions/<int:number>/restore/", workflow_restore, name="workflow-revision-restore"),
    path("workflows/<str:key>/duplicate/", workflow_duplicate, name="workflow-duplicate"),
    path("workflows/<str:key>/git/refresh/", workflow_refresh, name="workflow-git-refresh"),
    path("workflows/<str:key>/git/load/", workflow_load_git, name="workflow-load-git"),
    path("workflows/<str:key>/owners/", workflow_owners, name="workflow-owners"),
    path("workflows/<str:key>/git/push/", workflow_push, name="workflow-git-push"),
    path("workflows/<str:key>/git-status/", workflow_git_status, name="workflow-git-status"),
    path("workflows/<str:key>/adopt/", workflow_adopt, name="workflow-adopt"),
    path("workflows/<str:key>/archive/", workflow_archive, name="workflow-archive"),
    path("workflows/<str:key>/restore/", workflow_unarchive, name="workflow-restore"),
]
urlpatterns += router.urls
