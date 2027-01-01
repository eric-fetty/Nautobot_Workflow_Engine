# Workflow schema

This page is generated from `nautobot_workflow_engine/schema/workflow.schema.json`.
Do not edit it by hand. Run `invoke generate-schema-docs` after a schema change.

The schema is the only list of input types, column types, action types, and phase aliases.
Unknown keys are kept. `enabled` is operational state and is not part of the Git file.

## Workflow

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `key` | string | Workflow ID |  | Stable slug. It does not change after the first publish. |
| `name` | string | Name |  | Name shown on the launch page. |
| `description` | string | Description |  | What this workflow does. Trailing newlines are kept. |
| `category` | string | Category |  | Groups the workflow on the launch page. |
| `approval_required` | boolean | Require approval before running |  | When true on Nautobot 3.2+, launches can enter the approval pipeline. |
| `manual_duration_minutes` | integer | Manual effort per run (minutes) |  | Minutes this work takes by hand. The dashboard subtracts the automated run time. |
| `schedule` | ref `schedule` | ServiceNow change window |  | Lets people run this workflow inside an approved ServiceNow change window. YAML key: schedule.servicenow. |
| `inputs` | array | Inputs |  | Fields the person launching the workflow fills in. YAML key: inputs. |
| `pre_actions` | array | Before |  | Runs first, and also when a scheduled run is created. If one fails, nothing else runs. YAML key: pre_actions. Aliases: `pre-actions`, `before_actions`, `before-actions` |
| `actions` | array | Main |  | Runs in order. A failure is recorded and the remaining main steps still run. YAML key: actions. Aliases: `main_actions`, `main-actions` |
| `post_actions` | array | Always after |  | Always runs last, even after failures. Its failure does not fail the run. YAML key: post_actions. Aliases: `post-actions`, `after_actions`, `after-actions` |

## input

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `key` | string | Variable name |  | Use it as {{ inputs.<name> }}. Generated from the label. YAML key: key. |
| `label` | string | Label |  | Text shown beside the field on the launch form. YAML key: label. |
| `type` | `string`, `integer`, `boolean`, `choice`, `multichoice`, `object`, `multiobject`, `list`, `listdict` | Field type |  | Text, whole number, yes/no, pick one, pick many, Nautobot object, list of text, or table. YAML key: type. |
| `required` | boolean | Required |  | The person launching the workflow must fill this in. YAML key: required. |
| `sensitive` | boolean | Sensitive (mask and redact) |  | Mask this input on the launch form and always redact its value in logs, issues, replay packs and exports. YAML key: sensitive. |
| `default` |  | Default |  | A scalar, list, or object, matching the input type. |
| `help_text` | string | Help text |  | Shown under the field on the launch form. YAML key: help_text. |
| `placeholder` | string | Placeholder |  | Grey hint inside the empty field. YAML key: placeholder. |
| `depends_on` | array | Wait for these fields |  | This field stays hidden until the listed fields have values. Their values can be used in this field's filter. Select more than one, or clear the list. YAML key: depends_on. |
| `show_if` | one of | Show only when | yes | Show this field only when the condition is true. Every row must match, or write a Jinja template. Jinja2 is allowed. YAML key: show_if. |
| `choices` | one of | Options | yes | A list of value and label options, or a Jinja template that returns them. Jinja2 is allowed. YAML key: choices. |
| `model` | string | Object type |  | Which Nautobot object this field picks, for example a device. YAML key: model. |
| `filter` | object | Filter |  | Limit which objects are offered. YAML key: filter. |
| `columns` | array | Columns |  | Columns of a table input. YAML key: columns. |
| `validators` | array | Validation rules |  | A pattern the value must match, plus the error text people see. YAML key: validators. |
| `min_value` | number | Minimum |  | Smallest allowed number, inclusive. YAML key: min_value. |
| `max_value` | number | Maximum |  | Largest allowed number, inclusive. YAML key: max_value. |
| `min_items` | integer | At least |  | Minimum number of lines in a list. YAML key: min_items. |
| `max_items` | integer | At most |  | Maximum number of lines in a list. YAML key: max_items. |
| `min_rows` | integer | At least |  | Minimum number of table rows. YAML key: min_rows. |
| `max_rows` | integer | At most |  | Maximum number of table rows. Extra CSV rows are skipped. YAML key: max_rows. |
| `csv_import` | boolean | Allow CSV import |  | On by default. Set false to hide Import CSV and Download template. The file is read in the browser and is not stored. YAML key: csv_import. |

## choice

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `value` |  | Value |  | Value stored when this option is picked. YAML key: value. |
| `label` | string | Label |  | Text shown for this option. YAML key: label. |

## column

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `key` | string | Key |  | Column name stored on each row. YAML key: key. |
| `label` | string | Label |  | Column heading. YAML key: label. |
| `type` | `string`, `integer`, `number`, `boolean`, `choice` | Type |  | Text, whole number, decimal number, yes/no, or choice. integer rejects decimals. number keeps them. YAML key: type. |
| `required` | boolean | Required |  | The row must include this column. YAML key: required. |
| `unique` | boolean | Unique |  | Values in this column cannot repeat. YAML key: unique. |
| `choices` | one of | Options | yes | Options for a choice column, or a Jinja template. Jinja2 is allowed. YAML key: choices. |
| `validators` | array | Validators |  | Patterns a column value must match. YAML key: validators. |
| `min_value` | number | Minimum |  | Smallest allowed value in this column, inclusive. YAML key: min_value. |
| `max_value` | number | Maximum |  | Largest allowed value in this column, inclusive. YAML key: max_value. |

## validator

One validation rule on a `string` or `list` input, or on a table column. The value must match `regex` (Python `re.search` on the server, JavaScript `RegExp.test` in the browser). Anchor with `^` and `$` to match the whole value. On a `list` input every line is checked, and on a table column every cell. A pattern that Python can't compile is a validation error (`regex_invalid`). The builder's **Insert preset** menu fills in one of the rules listed under [Validation presets](#validation-presets).

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `regex` | string | Pattern |  | Regular expression the value must match. YAML key: regex. |
| `message` | string | Message |  | Error shown when the value does not match. YAML key: message. |
| `flags` | array | Flags |  | Regex flags. Case-insensitive ignores letter case. Multi-line makes ^ and $ match at each line. Dot matches newline lets . match a line break. Verbose is Python-only: the browser can't apply it, so only the server enforces a verbose rule correctly. YAML key: flags. |

## action

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `type` | `nautobot`, `awx` | Type |  | Run a Nautobot script or launch an AWX job template. YAML key: type. |
| `label` | string | Step name |  | The name on the card. Defaults to name, and is written only when it differs. YAML key: label. |
| `name` | string | Step name |  | Results are available as {{ results.<name> }}. The name is the key and locks after the first publish. YAML key: name. |
| `when` | one of | Run only if | yes | Run this step only when the condition is true. A Jinja2 template such as {{ inputs.confirm }}, or a structured condition such as {var: inputs.confirm, op: is_true}. YAML key: when. |
| `script` | string | Script | yes | Script path under the scripts directory. YAML key: script. |
| `with` | object | Script parameters | yes | Values passed to the script. Each value can be a Jinja template. Jinja2 is allowed. YAML key: with. |
| `template_id` | integer | Job template |  | The numeric job template ID from AWX. YAML key: template_id. |
| `extra_vars` | object | Extra variables | yes | Variables passed to the AWX job. Each value can be a Jinja template. Jinja2 is allowed. YAML key: extra_vars. |
| `monitor` | boolean | Wait for the AWX job to finish |  | The step waits until AWX reports the job is done. YAML key: monitor. |

## Schedule

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `servicenow` | ref `servicenow` |  |  |  |

## ServiceNow

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `integration_name` | string | Integration |  | External Integration to use. Defaults to ServiceNow. YAML key: integration_name. |
| `change_input_key` | string | Change ticket input |  | Input that holds the change ticket number. YAML key: change_input_key. |
| `allowed_states` | array | Allowed states |  | Change states that allow the run, for example Scheduled or Implement. YAML key: allowed_states. |
| `timezone` | string | Timezone |  | IANA timezone of the change window, or UTC. YAML key: timezone. |
| `start_fields` | array | Start fields |  | ServiceNow fields to read the window start from, tried in order. YAML key: start_fields. |
| `end_fields` | array | End fields |  | ServiceNow fields to read the window end from, tried in order. YAML key: end_fields. |
| `ticket_regex` | string | Ticket pattern |  | Pattern the ticket number must match, for example CHG\d{7}. YAML key: ticket_regex. |
| `require_approved` | boolean | Require approved |  | Only accept changes that are already approved. YAML key: require_approved. |

## input_group

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `group` | string | Group heading |  |  |
| `when` | one of | Show group when |  |  |
| `inputs` | array | Grouped inputs |  |  |

## action_block

| Field | Type | Label | Code | Description |
| --- | --- | --- | --- | --- |
| `block` | string | Block heading |  |  |
| `when` | one of | Run block when |  |  |
| `steps` | array | Block steps |  |  |

## Validation presets

The builder's **Insert preset** menu adds one of these rules. The pattern and message stay editable.
Each pattern reads the same in Python and in browsers, and the tests check every example in both.

| Preset | Accepts, for example | Rejects, for example |
| --- | --- | --- |
| Hostname | `core-sw01`, `rtr1.dc1.example.com`, `LEAF-101` | `-leaf1`, `leaf1-`, `sw 01` |
| IPv4 address | `10.0.0.1`, `192.168.1.254`, `0.0.0.0` | `256.1.1.1`, `10.0.0`, `10.0.0.1/24` |
| IPv4 network (CIDR) | `10.20.0.0/24`, `192.168.0.0/16`, `0.0.0.0/0` | `10.20.0.0`, `10.20.0.0/33`, `10.20.0.0/` |
| MAC address | `00:1A:2B:3C:4D:5E`, `00-1a-2b-3c-4d-5e`, `001a.2b3c.4d5e` | `00:1A:2B:3C:4D`, `00:1A-2B:3C:4D:5E`, `001A2B3C4D5E` |
| Interface name | `GigabitEthernet1/0/1`, `Gi1/0/24`, `Ethernet1/1.100` | `1/0/1`, `Gi 1/0/1`, `Gi1//1` |
| VLAN name | `USERS`, `voice_vlan`, `mgmt-10` | `users vlan`, `-users`, `_users` |
| ServiceNow change number | `CHG0012345`, `CHG9999999` | `CHG12345`, `chg0012345`, `INC0012345` |

The rules each preset inserts:

```yaml
# Hostname
- regex: "^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
  message: "Enter a hostname: letters, numbers, and hyphens, with dots between parts (for example core-sw01.lab.example.com)."
# IPv4 address
- regex: "^(?:(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])$"
  message: "Enter an IPv4 address, like 10.0.0.1."
# IPv4 network (CIDR)
- regex: "^(?:(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])/(?:3[0-2]|[12]?[0-9])$"
  message: "Enter an IPv4 network with its prefix length, like 10.20.0.0/24."
# MAC address
- regex: "^(?:[0-9A-Fa-f]{2}([:-])(?:[0-9A-Fa-f]{2}\\1){4}[0-9A-Fa-f]{2}|[0-9A-Fa-f]{4}\\.[0-9A-Fa-f]{4}\\.[0-9A-Fa-f]{4})$"
  message: "Enter a MAC address, like 00:1A:2B:3C:4D:5E, 00-1a-2b-3c-4d-5e, or 001a.2b3c.4d5e."
# Interface name
- regex: "^[A-Za-z][A-Za-z-]*[0-9]+(?:[/:][0-9]+)*(?:\\.[0-9]+)?$"
  message: "Enter an interface name, like GigabitEthernet1/0/1, Ethernet1/1.100, xe-0/0/0, or Port-channel10."
# VLAN name
- regex: "^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$"
  message: "Use 1 to 32 letters, numbers, hyphens, underscores, or dots, starting with a letter or number."
# ServiceNow change number
- regex: "^CHG[0-9]{7}$"
  message: "Enter a ServiceNow change number, like CHG0012345."
```

## Phase aliases

| Canonical key | Aliases |
| --- | --- |
| `pre_actions` | `pre-actions`, `before_actions`, `before-actions` |
| `actions` | `main_actions`, `main-actions` |
| `post_actions` | `post-actions`, `after_actions`, `after-actions` |
