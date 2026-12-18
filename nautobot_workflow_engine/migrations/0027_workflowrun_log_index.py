"""Add log_index JSONField to WorkflowRun for structured Debug Log indexing."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Add WorkflowRun.log_index."""

    dependencies = [
        ("nautobot_workflow_engine", "0026_issue_fix_linked_event"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowrun",
            name="log_index",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Structured index of Debug Log entries (time, level, phase, step, run, start_line, end_line).",
            ),
        ),
    ]
