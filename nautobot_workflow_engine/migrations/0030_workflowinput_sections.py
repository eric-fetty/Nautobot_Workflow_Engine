"""Add optional section and section_when fields to WorkflowInput."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Store section header label and optional section condition on inputs."""

    dependencies = [
        ("nautobot_workflow_engine", "0029_issues_digests_and_sensitive"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowinput",
            name="section",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="workflowinput",
            name="section_when",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
