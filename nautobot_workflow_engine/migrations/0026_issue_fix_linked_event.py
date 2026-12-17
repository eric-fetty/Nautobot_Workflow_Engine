"""Add fix_linked to IssueDelivery.event choices."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the fix_linked email event choice."""

    dependencies = [
        ("nautobot_workflow_engine", "0025_issue_email"),
    ]

    operations = [
        migrations.AlterField(
            model_name="issuedelivery",
            name="event",
            field=models.CharField(
                choices=[
                    ("new_report", "New report"),
                    ("new_failure", "New failed-run issue"),
                    ("repeat", "Failure seen 10 or 100 times"),
                    ("regression", "Reopened as a regression"),
                    ("assigned", "Assigned"),
                    ("status_changed", "Status changed"),
                    ("fix_linked", "Fix linked"),
                    ("test", "Test email"),
                ],
                max_length=32,
            ),
        ),
    ]
