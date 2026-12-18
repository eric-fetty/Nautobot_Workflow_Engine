# Issues & Feedback PR 2: each run records the code it used (commit, repository files, AWX jobs).

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("nautobot_workflow_engine", "0022_run_revision_and_debug_log_visibility"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowrun",
            name="code_used",
            field=models.JSONField(
                blank=True,
                help_text="The Git commit and the repository files and AWX jobs this run used (see code_used.py).",
                null=True,
            ),
        ),
    ]
