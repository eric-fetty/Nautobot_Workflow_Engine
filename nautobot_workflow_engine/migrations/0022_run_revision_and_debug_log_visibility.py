# Issues & Feedback PR 2: each run records the revision and definition it used, and an install
# that already has runs keeps showing the Debug Log to everyone who can see a run.

import django.db.models.deletion
from django.db import migrations, models

from nautobot_workflow_engine.run_log import keep_debug_log_visible_on_upgrade


class Migration(migrations.Migration):
    dependencies = [
        ("nautobot_workflow_engine", "0021_issues_foundation"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowrun",
            name="revision",
            field=models.ForeignKey(
                blank=True,
                help_text="The published revision this run used.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="runs",
                to="nautobot_workflow_engine.workflowrevision",
            ),
        ),
        migrations.AddField(
            model_name="workflowrun",
            name="revision_number",
            field=models.PositiveIntegerField(
                blank=True, help_text="The revision's number, kept if the revision is deleted.", null=True
            ),
        ),
        migrations.AddField(
            model_name="workflowrun",
            name="definition_snapshot",
            field=models.JSONField(
                blank=True, help_text="A copy of the workflow definition this run used, for exact replay.", null=True
            ),
        ),
        migrations.RunPython(keep_debug_log_visible_on_upgrade, migrations.RunPython.noop),
    ]
