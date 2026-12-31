# Conditions

A condition decides whether a step runs. Open a step and find **Condition**. A step without one shows **Always runs**. Choose **Run only if…** to add one.

There are two ways to write a condition, and you can switch between them with the toggle next to **Condition**:

- **Builder**: pick what to check, a comparison and a value, and combine rules with AND/OR groups. This is the default.
- **Jinja**: write the template yourself. Jinja keeps its full power: filters, `user`, object attributes, anything the step context offers.

![A step condition based on a launch-form input](../assets/images/builder/06-step-condition.png)

## The builder

Each rule has three parts:

1. **What to check**: an input from the launch form, or the **result** (status) or **output** of a step that runs before this one. Steps that run later are not offered, so a condition can't depend on something that hasn't happened yet. **Before** steps can be used from **Main** and **Always run at the end**.
2. **A comparison**, from the list below. The list only offers what fits: a Yes/No input offers **is Yes** and **is No**, a step result offers **is** and **is one of**, and so on.
3. **A value**, when the comparison needs one. Choices and step results show a list to pick from.

| Comparison | Op in YAML | Value | Matches when the value… |
| --- | --- | --- | --- |
| is | `equals` | text, number, true/false | equals it |
| is not | `not_equals` | text, number, true/false | doesn’t equal it |
| is one of | `in` | a list | equals any item |
| is not one of | `not_in` | a list | equals no item |
| contains | `contains` | text, number, true/false | is text that contains it, or a list that holds it |
| doesn’t contain | `not_contains` | text, number, true/false | doesn’t contain it |
| is empty | `is_empty` | none | is missing, empty text, an empty list, or none |
| is not empty | `is_not_empty` | none | has something in it |
| `>` `≥` `<` `≤` | `gt` `gte` `lt` `lte` | a number | is a number and compares that way. Text such as `"5"` doesn’t match. |
| is true / is Yes | `is_true` | none | comes out as true, 1, yes, on or y, the same rule a Jinja condition uses |
| is false / is No | `is_false` | none | doesn’t |

Choose **+ And** or **+ Or** under a rule to add a second one. With two or more rules, the builder shows **Run only if all of these match** or **any of these match**, which you can change. **+ Rule** adds a rule to a group, **+ Group** adds a nested group (for example *mode is soft* AND (*check failed* OR *force is Yes*)). The ✕ next to a rule removes it.

For a step's **output**, leave **field** empty to compare the whole output, or name a field such as `reachable` (use dots for nested fields, such as `facts.os`) to compare one part of it.

![A condition with a nested AND/OR group and an earlier step's output field](../assets/images/builder/07-condition-group.png)

If a step a rule checks never ran, for example because its own condition was false, that rule counts as not matching. This is true for every comparison, including **is not** and **is empty**.

## Jinja

**Jinja** in the condition header shows the condition as a template you can edit. The step runs when the template comes out as `true`, `1`, `yes`, `on` or `y`. Anyone with *Build workflows* can edit it.

**Builder** switches back, but only when nothing would be lost: the template has to be one the builder could have written itself (spacing and quote style don't matter). Anything else, such as a filter, `user`, `now()` or a `{% if %}` block, keeps the Jinja editor and shows **Advanced: stays in Jinja**. Nothing is rewritten or dropped.

![A Jinja condition the builder can't show stays in Jinja](../assets/images/builder/08-condition-advanced-jinja.png)

The builder writes templates like these, so they all switch back to the builder:

```jinja
{{ inputs.wait_for_recovery }}
{{ inputs.mode == "soft" }}
{{ results.check_reachable is defined and results.check_reachable.status == "failed" }}
{{ results.check_reachable is defined and results.check_reachable.return_value is mapping and results.check_reachable.return_value.reachable == true }}
{{ inputs.count is number and inputs.count > 5 }}
```

These stay in Jinja, and work exactly as before:

```text
{{ inputs.device.name.startswith("edge-") }}
{{ inputs.mode | upper == "SOFT" and user.username != "svc-automation" }}
{% if inputs.wait %}true{% endif %}
```

## How a condition is saved

A step's `when` in the workflow file (and in the builder's YAML view) is either:

- a **Jinja string**, exactly as before. Every existing workflow keeps working unchanged, and
- a **structured condition**: the rule tree the builder edits. Conditions you build or change in the builder are saved this way. Choosing **Jinja** saves the condition as a template string instead.

A structured condition is compiled to one Jinja template when the workflow is published or synced from Git, and that template is what runs. Preview run, the run page and the run log all use it, so a structured condition behaves exactly like the template it compiles to.

!!! note
    A workflow file that uses a structured `when` needs this version of the app or later. Older versions only understand Jinja strings.

## Structured conditions in YAML

This section is the reference for people and AI agents who write workflow files directly.

A **rule** has `var`, `op` and, unless the op takes none, `value`. A **group** has exactly one key, `all` (AND) or `any` (OR), holding a list of rules and groups. Groups nest up to 4 levels, with at most 50 rules.

`var` is a dotted path:

| `var` | Means |
| --- | --- |
| `inputs.<key>` | a launch-form input, such as `inputs.mode`. Keys with hyphens are fine: `inputs.change-id`. |
| `inputs.<key>.<attribute>` | an attribute of an input value, such as `inputs.device.name` |
| `results.<step>.status` | an earlier step's status: `success`, `failed` or `skipped` |
| `results.<step>.error` | an earlier step's error text |
| `results.<step>.return_value` | an earlier step's whole output |
| `results.<step>.return_value.<field>` | one field of the output, such as `results.check.return_value.facts.os` |

Other variables, such as `user`, need Jinja.

### Examples

One input:

```yaml
- type: nautobot
  name: wait_for_device
  script: scripts/wait_for_device.py
  when:
    var: inputs.wait_for_recovery
    op: is_true
```

An earlier step failed:

```yaml
- type: awx
  name: rollback
  template_id: 42
  when: {var: results.upgrade.status, op: equals, value: failed}
```

AND with a nested OR:

```yaml
- type: nautobot
  name: reboot
  script: scripts/reboot.py
  when:
    all:
      - {var: inputs.mode, op: in, value: [soft, hard]}
      - any:
          - {var: results.precheck.return_value.reachable, op: equals, value: true}
          - {var: inputs.force, op: is_true}
```

Numbers, lists and empty checks:

```yaml
- type: nautobot
  name: notify_large_change
  script: scripts/notify.py
  when:
    any:
      - {var: inputs.device_count, op: gt, value: 25}
      - {var: inputs.tags, op: contains, value: core}
      - {var: results.diff.return_value.lines, op: is_not_empty}
```

The last one compiles to:

```jinja
{{ (inputs.device_count is number and inputs.device_count > 25) or (inputs.tags is iterable and "core" in inputs.tags) or (results.diff is defined and results.diff.return_value is mapping and not (results.diff.return_value.lines is not defined or results.diff.return_value.lines is none or (results.diff.return_value.lines is sequence and results.diff.return_value.lines|length == 0))) }}
```

### Validation errors

Saving, publishing, Git sync and `POST /api/plugins/workflow-engine/builder/validate/` check structured conditions and return one error per problem. Each error has a JSON Pointer to the exact part to fix, a code, and a message that says how to fix it:

```text
{"pointer": "/actions/2/when/all/1/op", "code": "condition_op",
 "message": "Unknown op \"==\". Did you mean equals? Use one of: equals, not_equals, in, ..."}
{"pointer": "/actions/2/when/all/0/var", "code": "unknown_reference",
 "message": "There's no input site_code. Inputs: change_id, device, mode."}
{"pointer": "/pre_actions/0/when/var", "code": "step_order",
 "message": "results.reboot isn't a step that runs before this one. Earlier steps: none."}
```

| Code | Means |
| --- | --- |
| `condition_shape` | Not a rule or group, a group with no rules or two kinds, an unknown key, or too deep or too big |
| `condition_var` | `var` isn't a path the builder supports |
| `condition_op` | Unknown or missing `op` |
| `condition_value` | `value` is missing, not allowed, or the wrong type for the `op` |
| `unknown_reference` | `var` names an input the workflow doesn't have |
| `step_order` | `var` names a step that doesn't run before this one |

### JSON Schema

The machine-readable spec is `nautobot_workflow_engine/schema/condition.schema.json`. The API serves it at `GET /api/plugins/workflow-engine/builder/schema/?document=condition` (the same endpoint without `document` returns the whole workflow schema). It is reproduced here:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://github.com/eric-fetty/Nautobot_Workflow_Engine/condition.schema.json",
  "title": "Structured step condition",
  "description": "The structured form of a step's `when`. It compiles to the Jinja template the step runs with. A Jinja string is still accepted for `when` and keeps full power.",
  "$ref": "#/$defs/node",
  "$defs": {
    "node": {
      "oneOf": [
        {
          "$ref": "#/$defs/rule"
        },
        {
          "$ref": "#/$defs/all"
        },
        {
          "$ref": "#/$defs/any"
        }
      ]
    },
    "all": {
      "description": "Every child must be true (AND).",
      "type": "object",
      "properties": {
        "all": {
          "type": "array",
          "minItems": 1,
          "items": {
            "$ref": "#/$defs/node"
          }
        }
      },
      "required": [
        "all"
      ],
      "additionalProperties": false
    },
    "any": {
      "description": "At least one child must be true (OR).",
      "type": "object",
      "properties": {
        "any": {
          "type": "array",
          "minItems": 1,
          "items": {
            "$ref": "#/$defs/node"
          }
        }
      },
      "required": [
        "any"
      ],
      "additionalProperties": false
    },
    "rule": {
      "description": "One comparison. If var reads a step that never ran, the rule is false.",
      "type": "object",
      "properties": {
        "var": {
          "description": "inputs.<key>[.<attribute>...], results.<step>.status, results.<step>.error, or results.<step>.return_value[.<field>...]",
          "type": "string",
          "pattern": "^(inputs\\.[^.\\s\\[\\]\"'{}]+(\\.[^.\\s\\[\\]\"'{}]+)*|results\\.[^.\\s\\[\\]\"'{}]+\\.(status|error|return_value(\\.[^.\\s\\[\\]\"'{}]+)*))$"
        },
        "op": {
          "enum": [
            "equals",
            "not_equals",
            "in",
            "not_in",
            "contains",
            "not_contains",
            "is_empty",
            "is_not_empty",
            "gt",
            "gte",
            "lt",
            "lte",
            "is_true",
            "is_false"
          ]
        },
        "value": {
          "description": "Depends on op: a scalar, a non-empty list (in, not_in), a number (gt, gte, lt, lte), or absent (is_empty, is_not_empty, is_true, is_false). A step status is success, failed or skipped."
        }
      },
      "required": [
        "var",
        "op"
      ],
      "additionalProperties": false,
      "allOf": [
        {
          "if": {
            "properties": {
              "op": {
                "enum": [
                  "equals",
                  "not_equals"
                ]
              }
            }
          },
          "then": {
            "required": [
              "value"
            ],
            "properties": {
              "value": {
                "type": [
                  "string",
                  "number",
                  "boolean",
                  "null"
                ]
              }
            }
          }
        },
        {
          "if": {
            "properties": {
              "op": {
                "enum": [
                  "contains",
                  "not_contains"
                ]
              }
            }
          },
          "then": {
            "required": [
              "value"
            ],
            "properties": {
              "value": {
                "type": [
                  "string",
                  "number",
                  "boolean"
                ]
              }
            }
          }
        },
        {
          "if": {
            "properties": {
              "op": {
                "enum": [
                  "in",
                  "not_in"
                ]
              }
            }
          },
          "then": {
            "required": [
              "value"
            ],
            "properties": {
              "value": {
                "type": "array",
                "minItems": 1,
                "items": {
                  "type": [
                    "string",
                    "number",
                    "boolean"
                  ]
                }
              }
            }
          }
        },
        {
          "if": {
            "properties": {
              "op": {
                "enum": [
                  "gt",
                  "gte",
                  "lt",
                  "lte"
                ]
              }
            }
          },
          "then": {
            "required": [
              "value"
            ],
            "properties": {
              "value": {
                "type": "number"
              }
            }
          }
        },
        {
          "if": {
            "properties": {
              "op": {
                "enum": [
                  "is_empty",
                  "is_not_empty",
                  "is_true",
                  "is_false"
                ]
              }
            }
          },
          "then": {
            "properties": {
              "value": {
                "type": "null"
              }
            }
          }
        }
      ]
    }
  },
  "examples": [
    {
      "var": "inputs.confirm",
      "op": "is_true"
    },
    {
      "all": [
        {
          "var": "inputs.mode",
          "op": "equals",
          "value": "soft"
        },
        {
          "any": [
            {
              "var": "results.check.status",
              "op": "equals",
              "value": "failed"
            },
            {
              "var": "inputs.force",
              "op": "is_true"
            }
          ]
        }
      ]
    }
  ]
}
```

## Checking conditions

[Preview run](preview_run.md) follows every condition with the values in the Launch form preview and says why a step would be skipped. When a condition depends on an earlier step's output, it says that the outcome can only be known in a real run.

The builder refuses a condition that tests its own step or a later step.

## Choice and object value pickers

When a visual condition references a choice input or a Nautobot object input, the value control switches to a picker of that field's real options. For object inputs with **Allow "Create new"** enabled, select **+ Create new** (which stores `__create__` in YAML) or choose **is set** / **is empty**.
