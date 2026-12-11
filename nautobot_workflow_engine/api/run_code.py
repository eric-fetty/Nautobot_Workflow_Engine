"""REST: the code a run used (see ``code_used.py``)."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from nautobot_workflow_engine import code_used
from nautobot_workflow_engine.models import WorkflowRun
from nautobot_workflow_engine.run_log import can_see_debug_log


class RunCodeUsedView(APIView):
    """GET the repository, commit, files (with their contents) and AWX jobs a run used.

    Seen by the same people as the run's Debug Log: View debug logs, a superuser, or everyone when
    the "Debug Log visible to everyone" setting is on. Anyone who cannot view the run gets a 404.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: OpenApiTypes.OBJECT}, operation_id="workflow_runs_code_used")
    def get(self, request, pk):
        """The code record, contents redacted. ``recorded`` is false for runs from before it existed."""
        run = WorkflowRun.objects.restrict(request.user, "view").select_related("workflow").filter(pk=pk).first()
        if run is None:
            raise NotFound("Workflow run not found.")
        if not can_see_debug_log(request.user, run):
            raise PermissionDenied("You need the View debug logs permission to see the code a run used.")
        record = code_used.view(run.code_used, with_content=True)
        return Response({"run": str(run.pk), "recorded": record is not None, "code_used": record})
