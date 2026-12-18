"""Add debug re-run fields to WorkflowRun (Issues & Feedback phase 2, PR 8)."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Add WorkflowRun.debug_logging, rerun_of, issue and approval_bypassed."""

    dependencies = [
        ("nautobot_workflow_engine", "0027_workflowrun_log_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowrun",
            name="debug_logging",
            field=models.BooleanField(
                default=False, help_text="This run writes the verbose Debug Log (a debug re-run)."
            ),
        ),
        migrations.AddField(
            model_name="workflowrun",
            name="rerun_of",
            field=models.ForeignKey(
                blank=True,
                help_text="The original run this debug re-run repeats.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="debug_reruns",
                to="nautobot_workflow_engine.workflowrun",
            ),
        ),
        migrations.AddField(
            model_name="workflowrun",
            name="issue",
            field=models.ForeignKey(
                blank=True,
                help_text="The issue this debug re-run was started from.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="debug_reruns",
                to="nautobot_workflow_engine.workflowissue",
            ),
        ),
        migrations.AddField(
            model_name="workflowrun",
            name="approval_bypassed",
            field=models.BooleanField(
                default=False, help_text="Approval was skipped because this is a debug re-run."
            ),
        ),
    ]
