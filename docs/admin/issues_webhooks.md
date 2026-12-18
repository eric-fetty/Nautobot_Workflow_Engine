# Webhooks and Microsoft Teams

Issues & Feedback sends chat notifications through **Nautobot's built-in Webhooks** rather than adding a custom webhook channel. `WorkflowIssue` is a standard Nautobot model, so Nautobot fires webhooks whenever an issue is created, updated, or deleted, using the same secrets, SSL verification, and delivery queue you already manage in Nautobot.

## Event mapping

| Nautobot Webhook event | When it fires for `WorkflowIssue` |
| --- | --- |
| **Create** | A user submits **Report a problem** or auto-reporting opens a new failed-run issue. |
| **Update** | Status changes, assignee changes, repeat occurrence count increments, regression reopens, or a fixing revision is linked. |
| **Delete** | An issue is deleted (for example by an admin or retention cleanup). |

!!! note "Pointer-only payloads"
    Keep webhook templates pointer-only: send the issue reference, title, workflow, severity, status, occurrence count, and link back to Nautobot. Do **not** include raw log excerpts or run inputs in chat messages.

## Microsoft Teams setup (Adaptive Card)

Microsoft Teams supports incoming webhooks through **Teams Workflows (Power Automate)** ("Post to a channel when a webhook request is received").

### 1. Create the Teams Workflow URL

1. In Microsoft Teams, open the target channel, select **⋯ → Workflows**, and choose **Post to a channel when a webhook request is received**.
2. Name the workflow (for example, *Nautobot Workflow Engine Issues*), pick the team and channel, and copy the generated HTTPS webhook URL.

### 2. Add the Webhook in Nautobot

In Nautobot, open **Extensibility → Webhooks → Add** and fill in:

- **Name:** `Workflow Engine Issues -> Teams`
- **Content types:** `Workflow Engine > workflow issue`
- **Enabled:** checked
- **Events:** check **Create** and **Update** (optional: **Delete**)
- **URL:** paste your Teams Workflow HTTPS URL
- **HTTP method:** `POST`
- **HTTP content type:** `application/json`
- **Body template:** paste the Jinja2 template below (replace `https://nautobot.example.com` with your Nautobot base URL):

```jinja
{% set issue_url = "https://nautobot.example.com/plugins/workflow-engine/issues/" ~ data.id ~ "/" %}
{% set action_label = "New issue" if event == "created" else ("Issue updated" if event == "updated" else "Issue deleted") %}
{
  "type": "message",
  "attachments": [
    {
      "contentType": "application/vnd.microsoft.card.adaptive",
      "contentUrl": null,
      "content": {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
          {
            "type": "TextBlock",
            "size": "Medium",
            "weight": "Bolder",
            "text": "{{ action_label }}: {{ data.reference | default('WFI') }} — {{ data.title | default('Workflow issue') | replace('"', '\\"') }}"
          },
          {
            "type": "FactSet",
            "facts": [
              { "title": "Workflow", "value": "{{ data.workflow_name | default('—') | replace('"', '\\"') }}" },
              { "title": "Kind", "value": "{{ data.kind | default('—') }}" },
              { "title": "Severity", "value": "{{ data.severity | default('—') }}" },
              { "title": "Status", "value": "{{ data.status | default('—') }}" },
              { "title": "Occurrences", "value": "{{ data.occurrence_count | default(1) }}" }
            ]
          }
        ],
        "actions": [
          {
            "type": "Action.OpenUrl",
            "title": "Open in Nautobot",
            "url": "{{ issue_url }}"
          }
        ]
      }
    }
  ]
}
```

### 3. Optional: filter noisy updates

If you only want Teams posts when a new issue opens, check **Create** only. To also notify on status changes or high-severity issues, keep **Update** checked or add a condition in your Power Automate flow on `data.severity` or `data.status`.

## Other chat platforms

The same Nautobot Webhook works for Slack, Mattermost, or PagerDuty by replacing the **Body template** with that platform's JSON payload format (for example `{"text": "[{{ data.reference }}] {{ data.title }} ({{ data.status }}) — https://nautobot.example.com/plugins/workflow-engine/issues/{{ data.id }}/"}` for Slack).

## Security

- Store webhook URLs and optional HMAC secrets in Nautobot's own Webhook configuration — Workflow Engine never stores webhook URLs or opens webhook connections itself.
- When **Issues & Feedback** is turned off, no `WorkflowIssue` rows are created and no issue webhooks fire.
