# Run history retention: a small record of what each cleanup removed.

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("nautobot_workflow_engine", "0019_workflowrun_freeze_fields"),
    ]

    operations = [
        migrations.CreateModel(
            name="RunRetentionRecord",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, unique=True
                    ),
                ),
                ("created", models.DateTimeField(auto_now_add=True, null=True)),
                ("last_updated", models.DateTimeField(auto_now=True, null=True)),
                ("trigger", models.CharField(default="scheduled", max_length=16)),
                ("runs_removed", models.PositiveIntegerField(default=0)),
                ("by_status", models.JSONField(blank=True, default=dict)),
                ("cutoff", models.DateTimeField()),
                ("oldest_removed", models.DateTimeField(blank=True, null=True)),
                ("newest_removed", models.DateTimeField(blank=True, null=True)),
                ("policy", models.JSONField(blank=True, default=dict)),
            ],
            options={
                "ordering": ["-created"],
            },
        ),
    ]
