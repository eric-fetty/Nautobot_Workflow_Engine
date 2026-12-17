"""Workflow owners: people and groups who look after a workflow.

Owners are Nautobot metadata, like tags: set in the builder or the REST API, never written to the
workflow YAML and left alone by Git sync. Owners may read the Debug Log of their workflow's runs
and see their workflow's issues. That access comes from one managed object permission,
"Workflow Engine: Workflow owners", whose constraints match the workflow's owners and whose users
and groups are kept in step with the ownership rows. Don't edit its members by hand.
"""

import logging

from django.db import transaction

logger = logging.getLogger(__name__)

OWNERS_PERMISSION = "Workflow Engine: Workflow owners"
OWNERS_PERMISSION_DESCRIPTION = (
    "Managed by the Workflow Engine from each workflow's Owners. Lets owners see their workflows' runs, "
    "Debug Logs and issues. Members are replaced whenever owners change, so don't edit them here."
)
OWNERS_CONSTRAINTS = [{"workflow__ownerships__user": "$user"}, {"workflow__ownerships__group__user": "$user"}]
OWNERS_ACTIONS = ["view", "view_debug_log"]


def owners_permission():
    """The managed owners permission, created on first use."""
    from django.contrib.contenttypes.models import ContentType
    from nautobot.users.models import ObjectPermission

    from .models import WorkflowIssue, WorkflowRun

    permission, created = ObjectPermission.objects.get_or_create(
        name=OWNERS_PERMISSION,
        defaults={
            "description": OWNERS_PERMISSION_DESCRIPTION,
            "actions": OWNERS_ACTIONS,
            "constraints": OWNERS_CONSTRAINTS,
            "enabled": True,
        },
    )
    if created:
        permission.object_types.set(
            [ContentType.objects.get_for_model(WorkflowRun), ContentType.objects.get_for_model(WorkflowIssue)]
        )
    return permission


def sync_owners_permission():
    """Make the managed permission's users and groups exactly the current owners."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import WorkflowOwnership

    permission = owners_permission()
    user_ids = set(WorkflowOwnership.objects.filter(user__isnull=False).values_list("user_id", flat=True))
    group_ids = set(WorkflowOwnership.objects.filter(group__isnull=False).values_list("group_id", flat=True))
    permission.users.set(get_user_model().objects.filter(pk__in=user_ids))
    permission.groups.set(Group.objects.filter(pk__in=group_ids))
    return permission


def is_owner(user, workflow):
    """True when ``user`` is a direct owner or member of an owning group on ``workflow``."""
    from django.db.models import Q

    from .models import WorkflowOwnership

    if workflow is None or not getattr(user, "is_authenticated", False):
        return False
    return WorkflowOwnership.objects.filter(workflow=workflow).filter(Q(user=user) | Q(group__user=user)).exists()


def owner_rows(workflow):
    """Owners of ``workflow`` for the API and the builder."""
    rows = []
    for item in workflow.ownerships.select_related("user", "group").order_by("role", "pk"):
        if item.user_id:
            name = item.user.get_full_name() or item.user.get_username()
            rows.append(
                {
                    "type": "user",
                    "id": str(item.user.pk),
                    "name": item.user.get_username(),
                    "label": name,
                    "role": item.role,
                }
            )
        else:
            rows.append(
                {
                    "type": "group",
                    "id": str(item.group.pk),
                    "name": item.group.name,
                    "label": item.group.name,
                    "role": item.role,
                }
            )
    return rows


class OwnerError(ValueError):
    """An owners list that can't be saved, with a message that says how to fix it."""


def parse_owners(entries):
    """Validate an owners list: ``[{"type": "user"|"group", "id" or "name": ..., "role": ...}]``."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from .models import OWNER_ROLE_CHOICES, OWNER_ROLE_OWNER

    if not isinstance(entries, list):
        raise OwnerError('Send a list of owners, for example [{"type": "user", "name": "jsmith", "role": "owner"}].')
    roles = {value for value, _label in OWNER_ROLE_CHOICES}
    users, groups, seen = get_user_model().objects, Group.objects, set()
    parsed = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise OwnerError(f"Owner {index + 1} must be an object with type, name (or id) and role.")
        kind = entry.get("type", "user")
        role = entry.get("role") or OWNER_ROLE_OWNER
        if role not in roles:
            raise OwnerError(f"Owner {index + 1}: role must be one of {', '.join(sorted(roles))}.")
        lookup = {"pk": entry["id"]} if entry.get("id") else None
        try:
            if kind == "user":
                found = users.get(**(lookup or {"username": entry.get("name", "")}), is_active=True)
            elif kind == "group":
                found = groups.get(**(lookup or {"name": entry.get("name", "")}))
            else:
                raise OwnerError(f"Owner {index + 1}: type must be user or group.")
        except (users.model.DoesNotExist, Group.DoesNotExist, ValueError) as exc:
            raise OwnerError(f"Owner {index + 1}: no {kind} called “{entry.get('name') or entry.get('id')}”.") from exc
        if (kind, found.pk) in seen:
            continue
        seen.add((kind, found.pk))
        parsed.append((kind, found, role))
    return parsed


def set_owners(workflow, parsed):
    """Replace ``workflow``'s owners with ``parsed`` (from :func:`parse_owners`) and sync the permission."""
    from .models import WorkflowOwnership

    with transaction.atomic():
        workflow.ownerships.all().delete()
        for kind, found, role in parsed:
            WorkflowOwnership.objects.create(
                workflow=workflow,
                role=role,
                user=found if kind == "user" else None,
                group=found if kind == "group" else None,
            )
        sync_owners_permission()
    return owner_rows(workflow)


def owner_choices(limit=1000):
    """Active people and all groups, for the builder's Owners picker."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    people = [
        {
            "type": "user",
            "id": str(user.pk),
            "name": user.get_username(),
            "label": user.get_full_name() or user.get_username(),
        }
        for user in get_user_model().objects.filter(is_active=True).order_by("username")[:limit]
    ]
    teams = [
        {"type": "group", "id": str(group.pk), "name": group.name, "label": group.name}
        for group in Group.objects.order_by("name")[:limit]
    ]
    return people + teams


def is_owner(user, workflow):
    """True when ``user`` owns ``workflow`` directly or through a group."""
    if workflow is None or not getattr(user, "is_authenticated", False):
        return False
    from django.db.models import Q

    return workflow.ownerships.filter(Q(user=user) | Q(group__user=user)).exists()


def owners_changed(sender, instance, **kwargs):  # pylint: disable=unused-argument
    """post_delete on ownership rows removed some other way (for example a deleted user): keep the permission in step."""
    try:
        transaction.on_commit(sync_owners_permission)
    except Exception:  # noqa: BLE001 - never block a delete
        logger.exception("Could not update the workflow owners permission")
