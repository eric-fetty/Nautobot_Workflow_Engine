"""Add optional group and group_when fields to WorkflowInput."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Store group heading and optional group condition on inputs."""

    dependencies = [
        ("nautobot_workflow_engine", "0029_issues_digests_and_sensitive"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowinput",
            name="group",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="workflowinput",
            name="group_when",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
