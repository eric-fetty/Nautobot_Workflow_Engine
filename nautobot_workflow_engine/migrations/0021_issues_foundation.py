# Issues & Feedback foundation: issues and their comments (timeline).

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("nautobot_workflow_engine", "0020_runretentionrecord"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkflowIssue",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, unique=True
                    ),
                ),
                ("created", models.DateTimeField(auto_now_add=True, null=True)),
                ("last_updated", models.DateTimeField(auto_now=True, null=True)),
                ("number", models.PositiveIntegerField(blank=True, editable=False, null=True, unique=True)),
                ("kind", models.CharField(default="problem", max_length=20)),
                ("status", models.CharField(default="new", max_length=20)),
                ("severity", models.CharField(default="medium", max_length=10)),
                ("title", models.CharField(max_length=200)),
                ("description", models.TextField(blank=True)),
                ("expected", models.TextField(blank=True)),
                ("actual", models.TextField(blank=True)),
                ("workflow_key", models.CharField(blank=True, max_length=100)),
                ("workflow_name", models.CharField(blank=True, max_length=200)),
                ("revision_number", models.PositiveIntegerField(blank=True, null=True)),
                ("step_name", models.CharField(blank=True, max_length=100)),
                ("phase", models.CharField(blank=True, max_length=20)),
                ("error_type", models.CharField(blank=True, max_length=200)),
                ("fingerprint", models.CharField(blank=True, db_index=True, max_length=64)),
                ("occurrence_count", models.PositiveIntegerField(default=1)),
                ("first_seen", models.DateTimeField(blank=True, null=True)),
                ("last_seen", models.DateTimeField(blank=True, null=True)),
                ("fixed_in_revision", models.PositiveIntegerField(blank=True, null=True)),
                ("acknowledged_at", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("inputs", models.JSONField(blank=True, default=dict)),
                ("log_source", models.CharField(blank=True, default="", max_length=10)),
                ("log_first_line", models.PositiveIntegerField(blank=True, null=True)),
                ("log_last_line", models.PositiveIntegerField(blank=True, null=True)),
                ("log_excerpt_snapshot", models.TextField(blank=True)),
                (
                    "assignee",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "duplicate_of",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="duplicates",
                        to="nautobot_workflow_engine.workflowissue",
                    ),
                ),
                (
                    "first_run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="issues_first_seen",
                        to="nautobot_workflow_engine.workflowrun",
                    ),
                ),
                (
                    "last_run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="issues_last_seen",
                        to="nautobot_workflow_engine.workflowrun",
                    ),
                ),
                (
                    "reporter",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "resolved_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "workflow",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="issues",
                        to="nautobot_workflow_engine.workflow",
                    ),
                ),
            ],
            options={
                "ordering": ["-number"],
            },
        ),
        migrations.CreateModel(
            name="IssueComment",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False, unique=True
                    ),
                ),
                ("created", models.DateTimeField(auto_now_add=True, null=True)),
                ("last_updated", models.DateTimeField(auto_now=True, null=True)),
                ("kind", models.CharField(default="comment", max_length=20)),
                ("agent_name", models.CharField(blank=True, max_length=100)),
                ("body", models.TextField()),
                (
                    "author",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "issue",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="comments",
                        to="nautobot_workflow_engine.workflowissue",
                    ),
                ),
            ],
            options={
                "ordering": ["created"],
            },
        ),
        migrations.AddIndex(
            model_name="workflowissue",
            index=models.Index(fields=["status", "workflow"], name="nwe_issue_status_wf_idx"),
        ),
    ]
