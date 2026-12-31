"""Add optional block and block_when fields to WorkflowAction."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Store action block heading and compiled block condition on actions."""

    dependencies = [
        ("nautobot_workflow_engine", "0030_workflowinput_sections"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowaction",
            name="block",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="workflowaction",
            name="block_when",
            field=models.TextField(blank=True, default=""),
        ),
    ]
