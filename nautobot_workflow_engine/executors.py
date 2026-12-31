"""Workflow execution engine with IP address filtering capabilities."""

import contextlib
import functools
import importlib.util
import inspect
import io
import ipaddress
import json
import logging
import os
import pathlib
import sys
import tempfile
import time
import traceback
from collections.abc import Mapping

import requests
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from jinja2 import StrictUndefined, Undefined
from jinja2.exceptions import SecurityError
from jinja2.runtime import Context
from jinja2.sandbox import ImmutableSandboxedEnvironment
from nautobot.extras.choices import SecretsGroupAccessTypeChoices, SecretsGroupSecretTypeChoices
from nautobot.extras.models import ExternalIntegration, SecretsGroupAssociation

from . import code_used
from .models import AwxRun, WorkflowRun
from .run_log import append_log, append_user_output, is_verbose_debug_log, record_definition
from .settings_helpers import get_setting

logger = logging.getLogger(__name__)


def _should_show_workflow(workflow):
    """Check if a workflow should be shown based on enabled status and settings."""
    show_disabled = get_setting("show_disabled", False)
    return workflow.enabled or show_disabled


def _get_workflow_queryset():
    """Get workflow queryset respecting the show_disabled setting."""
    from .models import Workflow

    show_disabled = get_setting("show_disabled", False)
    if show_disabled:
        return Workflow.objects.all()
    else:
        return Workflow.objects.filter(enabled=True)


def _ip_address(value):
    """Convert string to IPv4 or IPv6 address object."""
    try:
        return ipaddress.ip_address(value)
    except ValueError as e:
        raise ValueError(f"Invalid IP address '{value}': {e}")


def _ip_network(value, strict=True):
    """Convert string to IPv4 or IPv6 network object."""
    try:
        return ipaddress.ip_network(value, strict=strict)
    except ValueError as e:
        raise ValueError(f"Invalid IP network '{value}': {e}")


def _ip_interface(value):
    """Convert string to IPv4 or IPv6 interface object."""
    try:
        return ipaddress.ip_interface(value)
    except ValueError as e:
        raise ValueError(f"Invalid IP interface '{value}': {e}")


def _network_address(value):
    """Get network address from IP network or interface."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.network_address
    return value.network_address


def _broadcast_address(value):
    """Get broadcast address from IP network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.broadcast_address
    return value.broadcast_address


def _netmask(value):
    """Get netmask from IP network or interface."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.netmask
    return value.netmask


def _hostmask(value):
    """Get hostmask from IP network or interface."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.hostmask
    return value.hostmask


def _prefixlen(value):
    """Get prefix length from IP network or interface."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.prefixlen
    return value.prefixlen


def _num_addresses(value):
    """Get number of addresses in IP network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        return value.network.num_addresses
    return value.num_addresses


def _subnets(value, prefixlen_diff=1, new_prefix=None):
    """Get subnets from IP network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        value = value.network

    if new_prefix is not None:
        return list(value.subnets(new_prefix=new_prefix))
    else:
        return list(value.subnets(prefixlen_diff=prefixlen_diff))


def _supernet(value, prefixlen_diff=1, new_prefix=None):
    """Get supernet from IP network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        value = value.network

    if new_prefix is not None:
        return value.supernet(new_prefix=new_prefix)
    else:
        return value.supernet(prefixlen_diff=prefixlen_diff)


def _subnet_of(value, other):
    """Check if network is subnet of another network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    if isinstance(other, str):
        other = _ip_network(other, strict=False)

    if hasattr(value, "network"):  # interface object
        value = value.network
    if hasattr(other, "network"):  # interface object
        other = other.network

    return value.subnet_of(other)


def _supernet_of(value, other):
    """Check if network is supernet of another network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    if isinstance(other, str):
        other = _ip_network(other, strict=False)

    if hasattr(value, "network"):  # interface object
        value = value.network
    if hasattr(other, "network"):  # interface object
        other = other.network

    return value.supernet_of(other)


def _overlaps(value, other):
    """Check if two networks overlap."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    if isinstance(other, str):
        other = _ip_network(other, strict=False)

    if hasattr(value, "network"):  # interface object
        value = value.network
    if hasattr(other, "network"):  # interface object
        other = other.network

    return value.overlaps(other)


def _address_exclude(value, other):
    """Return networks that are in value but not in other."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    if isinstance(other, str):
        other = _ip_network(other, strict=False)

    if hasattr(value, "network"):  # interface object
        value = value.network
    if hasattr(other, "network"):  # interface object
        other = other.network

    return list(value.address_exclude(other))


def _hosts(value):
    """Get host addresses from IP network."""
    if isinstance(value, str):
        value = _ip_network(value, strict=False)
    elif hasattr(value, "network"):  # interface object
        value = value.network

    return list(value.hosts())


def _ip_in_network(ip_addr, network):
    """Check if IP address is in network."""
    if isinstance(ip_addr, str):
        ip_addr = _ip_address(ip_addr)
    if isinstance(network, str):
        network = _ip_network(network, strict=False)
    elif hasattr(network, "network"):  # interface object
        network = network.network

    return ip_addr in network


def _is_private(value):
    """Check if IP address or network is private."""
    if isinstance(value, str):
        try:
            value = _ip_address(value)
        except ValueError:
            value = _ip_network(value, strict=False)

    if hasattr(value, "network"):  # interface object
        return value.network.is_private

    return value.is_private


def _is_global(value):
    """Check if IP address or network is global."""
    if isinstance(value, str):
        try:
            value = _ip_address(value)
        except ValueError:
            value = _ip_network(value, strict=False)

    if hasattr(value, "network"):  # interface object
        return value.network.is_global

    return value.is_global


def _is_multicast(value):
    """Check if IP address or network is multicast."""
    if isinstance(value, str):
        try:
            value = _ip_address(value)
        except ValueError:
            value = _ip_network(value, strict=False)

    if hasattr(value, "network"):  # interface object
        return value.network.is_multicast

    return value.is_multicast


def _is_reserved(value):
    """Check if IP address or network is reserved."""
    if isinstance(value, str):
        try:
            value = _ip_address(value)
        except ValueError:
            value = _ip_network(value, strict=False)

    if hasattr(value, "network"):  # interface object
        return value.network.is_reserved

    return value.is_reserved


def _ip_version(value):
    """Get IP version (4 or 6) of address or network."""
    if isinstance(value, str):
        try:
            value = _ip_address(value)
        except ValueError:
            value = _ip_network(value, strict=False)

    if hasattr(value, "network"):  # interface object
        return value.network.version

    return value.version


def _from_json(value):
    """
    Convert a JSON string to a Python data structure.

    Args:
        value: JSON string to parse

    Returns:
        Parsed Python object (dict, list, etc.) or None if parsing fails
    """
    if value is None:
        return None

    if not isinstance(value, str):
        # If already a data structure, return as-is
        return value

    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        # Return None on parse error to avoid breaking template rendering
        return None


def _get_builtin_filters():
    """Return the built-in Jinja filters shipped with the plugin."""
    return {
        "ip_address": _ip_address,
        "ip_network": _ip_network,
        "ip_interface": _ip_interface,
        "network_address": _network_address,
        "broadcast_address": _broadcast_address,
        "netmask": _netmask,
        "hostmask": _hostmask,
        "prefixlen": _prefixlen,
        "num_addresses": _num_addresses,
        "subnets": _subnets,
        "supernet": _supernet,
        "subnet_of": _subnet_of,
        "supernet_of": _supernet_of,
        "overlaps": _overlaps,
        "address_exclude": _address_exclude,
        "hosts": _hosts,
        "ip_in_network": _ip_in_network,
        "is_private": _is_private,
        "is_global": _is_global,
        "is_multicast": _is_multicast,
        "is_reserved": _is_reserved,
        "ip_version": _ip_version,
        "fromjson": _from_json,
    }


_repo_pkg_cache = {}
_repo_filter_cache = {}


def _repo_revision_key(repo):
    """Get a revision key for the repository to use in caching."""
    for attr in ("current_head", "head", "commit", "tracked_commit", "last_updated"):
        val = getattr(repo, attr, None)
        if val:
            return str(val)
    return "db"


def _repo_cache_key(repo):
    """Build the cache key for a repository-backed runtime artifact."""
    return (repo.id, _repo_revision_key(repo))


def _get_internal_manager(model_class):
    """Return an unrestricted manager for internal support models when available."""
    return getattr(model_class, "_base_manager", model_class.objects)


def clear_repo_script_cache(repo):
    """Clear cached repository packages, filters, and Python modules for the given repository."""
    # Clear our package cache
    to_drop = [key for key in list(_repo_pkg_cache.keys()) if key[0] == repo.id]
    cached_dirs = []

    for key in to_drop:
        cached_dir = _repo_pkg_cache.pop(key, None)
        if cached_dir:
            cached_dirs.append(cached_dir)
            # Remove from sys.path if it exists
            if cached_dir in sys.path:
                sys.path.remove(cached_dir)

    for key in [key for key in list(_repo_filter_cache.keys()) if key[0] == repo.id]:
        _repo_filter_cache.pop(key, None)

    # Only clear Python modules that were loaded from our temporary directories
    modules_to_remove = []
    for module_name, module in list(sys.modules.items()):
        if hasattr(module, "__file__") and module.__file__:
            module_path = str(module.__file__)
            # Check if this module was loaded from any of our temp directories
            for cached_dir in cached_dirs:
                if module_path.startswith(cached_dir):
                    modules_to_remove.append(module_name)
                    break

    # Remove only the modules from our temp directories
    for module_name in modules_to_remove:
        sys.modules.pop(module_name, None)


def _ensure_materialized_package_parent(dst_file, temp_root):
    """Ensure each parent directory between dst_file and temp_root is a Python package."""
    cur = dst_file.parent
    while True:
        init_file = cur / "__init__.py"
        if not init_file.exists():
            cur.mkdir(parents=True, exist_ok=True)
            init_file.write_text("")
        if cur == temp_root:
            break
        cur = cur.parent


def _module_comes_from_temp_path(module):
    """Return True when a loaded module originates from a temporary filesystem path."""
    module_file = getattr(module, "__file__", None)
    if module_file and str(module_file).startswith(tempfile.gettempdir()):
        return True

    module_paths = getattr(module, "__path__", None)
    if module_paths:
        return any(str(path).startswith(tempfile.gettempdir()) for path in module_paths)

    return False


def _clear_temp_package_modules(*package_names):
    """Remove temp-backed top-level packages and descendants from sys.modules."""
    packages = tuple(name for name in package_names if name)
    if not packages:
        return

    modules_to_remove = []
    for module_name, module in list(sys.modules.items()):
        if not any(module_name == package or module_name.startswith(f"{package}.") for package in packages):
            continue
        if _module_comes_from_temp_path(module):
            modules_to_remove.append(module_name)

    for module_name in modules_to_remove:
        sys.modules.pop(module_name, None)


def _materialize_repo_package(repo):
    """Create a temporary Python package from repository files."""
    key = _repo_cache_key(repo)

    # Repo-backed modules live under shared top-level names like `scripts` and
    # `filters`, so clear any stale temp-backed packages before reusing or
    # recreating a materialized repository.
    _clear_temp_package_modules("scripts", "filters")

    cached_dir = _repo_pkg_cache.get(key)
    if cached_dir and os.path.isdir(cached_dir):
        if cached_dir not in sys.path:
            sys.path.insert(0, cached_dir)
        return cached_dir

    # Clear any existing modules from previous versions of this repo before creating new package
    clear_repo_script_cache(repo)

    temp_root = pathlib.Path(tempfile.mkdtemp(prefix=f"wfrepo_{repo.id}_{key[1]}_"))
    (temp_root / "__init__.py").write_text("# workflow temp package\n")

    # Import here to avoid circular import
    from .models import WorkflowFilterModule, WorkflowHelper

    materialized_paths = set()
    helper_manager = _get_internal_manager(WorkflowHelper)
    filter_manager = _get_internal_manager(WorkflowFilterModule)

    for stored_module in helper_manager.filter(source_repo=repo).order_by("file_path"):
        rel_path = pathlib.Path(stored_module.file_path)
        materialized_paths.add(rel_path.as_posix())
        dst_file = temp_root / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        _ensure_materialized_package_parent(dst_file, temp_root)
        dst_file.write_text(stored_module.content)

    for stored_module in filter_manager.filter(source_repo=repo).order_by("file_path"):
        rel_path = pathlib.Path(stored_module.file_path)
        normalized_path = rel_path.as_posix()
        if normalized_path in materialized_paths:
            raise RuntimeError(f"Duplicate Python module path found while materializing repository: {normalized_path}")
        materialized_paths.add(normalized_path)
        dst_file = temp_root / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        _ensure_materialized_package_parent(dst_file, temp_root)
        dst_file.write_text(stored_module.content)

    sys.path.insert(0, str(temp_root))
    _repo_pkg_cache[key] = str(temp_root)
    return str(temp_root)


def _import_repo_module(module_name, file_path):
    """Import a repository-backed Python module from an exact file path."""
    _clear_temp_package_modules(module_name.split(".", 1)[0], "scripts")

    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module '{module_name}' from '{file_path}'")

    sys.modules.pop(module_name, None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise RuntimeError(f"Unable to import module '{module_name}' from '{file_path}': {exc}") from exc
    return module


def _noting_filter(filter_callable, files):
    """Wrap a repository filter so the run that calls it records its module and helpers (code_used)."""

    @functools.wraps(filter_callable)
    def wrapper(*args, **kwargs):
        code_used.note_filter(files)
        return filter_callable(*args, **kwargs)

    return wrapper


def _filter_files(pkg_root, rel_path, modules_before):
    """The filter module's own text plus the repository helpers it imported, for ``code_used``."""
    try:
        own = (pkg_root / rel_path).read_text(encoding="utf-8", errors="replace")
        return [(rel_path.as_posix(), code_used.KIND_FILTER, own)] + code_used.imports_since(
            pkg_root, modules_before, skip_path=rel_path.as_posix()
        )
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not note the files of filter module %s", rel_path, exc_info=True)
        return []


def _load_repo_filter_registry(repo, force_reload=False):
    """Load and cache repo-backed Jinja filters for the given repository."""
    if not repo or not getattr(repo, "id", None):
        return {}

    key = _repo_cache_key(repo)
    if not force_reload and key in _repo_filter_cache:
        return _repo_filter_cache[key]

    from .models import WorkflowFilterModule

    pkg_root = pathlib.Path(_materialize_repo_package(repo))
    builtin_filters = _get_builtin_filters()
    repo_filters = {}

    filter_manager = _get_internal_manager(WorkflowFilterModule)
    for filter_module in filter_manager.filter(source_repo=repo).order_by("file_path"):
        rel_path = pathlib.Path(filter_module.file_path)
        module_name = rel_path.with_suffix("").as_posix().replace("/", ".")
        modules_before = code_used.snapshot_modules()
        module = _import_repo_module(module_name, pkg_root / rel_path)
        used_files = _filter_files(pkg_root, rel_path, modules_before)
        filters = getattr(module, "FILTERS", None)
        if not isinstance(filters, dict):
            raise RuntimeError(f"Filter module '{filter_module.file_path}' must define a FILTERS dictionary")

        for filter_name, filter_callable in filters.items():
            if not isinstance(filter_name, str) or not filter_name:
                raise RuntimeError(
                    f"Filter module '{filter_module.file_path}' contains an invalid filter name: {filter_name!r}"
                )
            if not callable(filter_callable):
                raise RuntimeError(f"Filter '{filter_name}' in '{filter_module.file_path}' must be a callable object")
            if filter_name in builtin_filters:
                raise RuntimeError(
                    f"Filter '{filter_name}' in '{filter_module.file_path}' collides with a built-in filter"
                )
            if filter_name in repo_filters:
                raise RuntimeError(f"Duplicate repo filter '{filter_name}' found in '{filter_module.file_path}'")
            repo_filters[filter_name] = _noting_filter(filter_callable, used_files)

    _repo_filter_cache[key] = repo_filters
    return repo_filters


def validate_repo_filter_modules(repo):
    """Validate repo-backed filter modules using the same import path used at runtime."""
    clear_repo_script_cache(repo)
    _load_repo_filter_registry(repo, force_reload=True)


TEMPLATE_SOURCE_LIMIT = 10 * 1024
WEB_RENDER_LIMIT = 1024 * 1024
_RANGE_LIMIT = 10_000
_DENIED_ATTRIBUTES = frozenset({"password", "token", "parameters", "get_secret_value", "get_value", "objects"})
_SENSITIVE_MODELS = (
    ("users", "user"),
    ("users", "token"),
    ("extras", "secret"),
    ("extras", "secretsgroup"),
    ("extras", "secretsgroupassociation"),
    ("sessions", "session"),
)
_sensitive_model_cache = None


def _sensitive_models():
    """Return model classes whose attributes must not be readable from a template."""
    global _sensitive_model_cache
    if _sensitive_model_cache is not None:
        return _sensitive_model_cache
    from django.apps import apps

    models = []
    for app_label, model_name in _SENSITIVE_MODELS:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue
        if model is not None:
            models.append(model)
    _sensitive_model_cache = tuple(models)
    return _sensitive_model_cache


def _is_token(obj):
    """Return True when ``obj`` is a Nautobot API token."""
    for model in _sensitive_models():
        if model._meta.label_lower == "users.token" and isinstance(obj, model):
            return True
    return False


def _is_sensitive_object(obj):
    """Return True when every attribute of ``obj`` is off limits in a template."""
    module = getattr(type(obj), "__module__", "") or ""
    if module.startswith("django.contrib.sessions"):
        return True
    return any(isinstance(obj, model) for model in _sensitive_models())


def _limited_range(*args):
    """A ``range`` implementation capped so a template cannot allocate a huge sequence."""
    values = range(*args)
    if len(values) > _RANGE_LIMIT:
        raise OverflowError(f"range is limited to {_RANGE_LIMIT} values")
    return values


# Django ORM internals a template never needs. Reaching one of these is how template injection
# escalates from reading data to running SQL, so neither the objects nor anything that hands
# one back is exposed.
_DANGEROUS_TYPE_PATHS = (
    ("django.db.models.sql.query", "Query"),
    ("django.db.models.sql.compiler", "SQLCompiler"),
    ("django.db.backends.base.base", "BaseDatabaseWrapper"),
    ("django.db.backends.utils", "CursorWrapper"),
    ("django.db.models.options", "Options"),
    ("django.apps.registry", "Apps"),
    ("django.db.utils", "ConnectionHandler"),
    ("django.db.models.query", "RawQuerySet"),
    ("django.apps.config", "AppConfig"),
)
_dangerous_types_cache = None

# Read and navigation methods a template may call on a manager or queryset.
_QUERYSET_SAFE_ATTRS = frozenset(
    {
        "aggregate",
        "alias",
        "all",
        "annotate",
        "contains",
        "count",
        "dates",
        "datetimes",
        "defer",
        "difference",
        "distinct",
        "earliest",
        "exclude",
        "exists",
        "explain",
        "filter",
        "first",
        "get",
        "intersection",
        "iterator",
        "last",
        "latest",
        "none",
        "only",
        "order_by",
        "ordered",
        "prefetch_related",
        "reverse",
        "select_related",
        "union",
        "values",
        "values_list",
    }
)
_queryset_stock_attrs_cache = None

# Methods that change data, refused on any manager or queryset even if not marked alters_data.
_QUERYSET_WRITE_ATTRS = frozenset(
    {
        "add",
        "set",
        "remove",
        "clear",
        "create",
        "delete",
        "update",
        "save",
        "get_or_create",
        "update_or_create",
        "bulk_create",
        "bulk_update",
    }
)

# ContentType methods that return another model's unrestricted manager or objects.
_CONTENT_TYPE_PIVOT_ATTRS = frozenset({"model_class", "get_object_for_this_type", "get_all_objects_for_this_type"})

# Projection methods that select every column when called without field names.
_BARE_PROJECTION_ATTRS = frozenset({"values", "values_list"})

# Methods whose positional string arguments are lookup paths (filters, ordering, projections).
_LOOKUP_PATH_METHODS = frozenset(
    {
        "aggregate",
        "alias",
        "annotate",
        "dates",
        "datetimes",
        "defer",
        "distinct",
        "earliest",
        "filter",
        "exclude",
        "get",
        "latest",
        "only",
        "order_by",
        "values",
        "values_list",
    }
)

# Secret-bearing fields that their models do not declare in sensitive_fields.
_EXTRA_SENSITIVE_FIELDS = {
    "extras.secret": ("parameters",),
    "extras.webhook": ("secret",),
    "sessions.session": ("session_key", "session_data"),
    "social_django.association": ("secret",),
    "social_django.partial": ("token",),
}
# Used when a model does not declare sensitive_fields (older platform versions).
_FALLBACK_SENSITIVE_FIELDS = {
    "users.user": ("password",),
    "users.token": ("key",),
}
_sensitive_names_cache = {}

_LOOKUP_SEP = "__"
_USER_IDENTITY_ATTRS = frozenset({"pk", "username", "email", "first_name", "last_name", "get_full_name"})
_MAX_EXPRESSION_DEPTH = 32


def _dangerous_types():
    """Return ORM and interpreter types that templates must not reach."""
    global _dangerous_types_cache
    if _dangerous_types_cache is None:
        import importlib
        from types import ModuleType

        found = [ModuleType]
        for module_name, class_name in _DANGEROUS_TYPE_PATHS:
            try:
                found.append(getattr(importlib.import_module(module_name), class_name))
            except (ImportError, AttributeError):
                continue
        _dangerous_types_cache = tuple(found)
    return _dangerous_types_cache


def _queryset_stock_attrs():
    """Return every attribute name defined by Django's stock manager and queryset classes."""
    global _queryset_stock_attrs_cache
    if _queryset_stock_attrs_cache is None:
        from django.db.models import Manager, QuerySet
        from django.db.models.manager import BaseManager

        _queryset_stock_attrs_cache = frozenset(dir(QuerySet)) | frozenset(dir(BaseManager)) | frozenset(dir(Manager))
    return _queryset_stock_attrs_cache


def _sensitive_field_names(model):
    """Return the field names of ``model`` whose values a template must never read or probe."""
    label = model._meta.label_lower
    cached = _sensitive_names_cache.get(label)
    if cached is not None:
        return cached
    declared = tuple(getattr(model, "sensitive_fields", ()) or ())
    if not declared:
        declared = _FALLBACK_SENSITIVE_FIELDS.get(label, ())
    names = frozenset(declared) | frozenset(_EXTRA_SENSITIVE_FIELDS.get(label, ()))
    _sensitive_names_cache[label] = names
    return names


def _check_lookup_path(model, lookup_path):
    """Raise ``SecurityError`` when a lookup path reads or tests a sensitive field.

    Walks ``a__b__c`` from ``model`` across relations. Filtering counts too: a prefix or pattern
    lookup answers whether a row matches, which is enough to rebuild a value character by character.
    """
    from django.core.exceptions import FieldDoesNotExist
    from jinja2.exceptions import SecurityError

    if not isinstance(lookup_path, str) or model is None:
        return
    opts = model._meta
    for part in lookup_path.lstrip("-").split(_LOOKUP_SEP):
        if opts is None:
            return
        name = opts.pk.name if part == "pk" else part
        try:
            field = opts.get_field(name)
        except (FieldDoesNotExist, AttributeError):
            # A lookup or transform such as ``startswith``, or an unknown name Django will reject.
            return
        owner = getattr(field, "model", None) or opts.model
        if name in _sensitive_field_names(owner):
            raise SecurityError(f"{owner._meta.label}.{name} is a sensitive field and cannot be used in a template.")
        related_model = getattr(field, "related_model", None)
        opts = related_model._meta if related_model is not None else None


def _check_expression(model, value, depth=0):
    """Raise ``SecurityError`` when an expression, or a string naming a field, uses a sensitive field."""
    from django.db.models import Q

    if depth > _MAX_EXPRESSION_DEPTH or model is None:
        return
    if isinstance(value, str):
        _check_lookup_path(model, value)
        return
    if isinstance(value, Q):
        for child in value.children:
            if isinstance(child, Q):
                _check_expression(model, child, depth + 1)
            elif isinstance(child, tuple) and child:
                _check_lookup_path(model, child[0])
                if len(child) > 1:
                    _check_expression(model, child[1], depth + 1)
        return
    name = getattr(value, "name", None)
    if isinstance(name, str) and type(value).__name__ in ("F", "OuterRef", "ResolvedOuterRef"):
        _check_lookup_path(model, name)
    sources = getattr(value, "get_source_expressions", None)
    if callable(sources):
        for source in sources():
            if source is not None:
                _check_expression(model, source, depth + 1)


def _projection_model(owner):
    """Return the model a manager or queryset yields rows of, or ``None``."""
    from django.db.models import QuerySet
    from django.db.models.manager import BaseManager

    if isinstance(owner, QuerySet):
        return owner.model
    if isinstance(owner, BaseManager):
        try:
            return owner.get_queryset().model
        except Exception:  # noqa: BLE001 - the call itself will raise the same error
            return getattr(owner, "model", None)
    return None


def _check_queryset_call(func, args, kwargs):
    """Check a manager or queryset method call for sensitive lookup paths."""
    name = getattr(func, "__name__", "")
    model = _projection_model(getattr(func, "__self__", None))
    if model is None:
        return
    if name in _LOOKUP_PATH_METHODS:
        for arg in args:
            _check_expression(model, arg)
    if name in ("filter", "exclude", "get"):
        for key in kwargs:
            _check_lookup_path(model, key)
    for value in kwargs.values():
        _check_expression(model, value)


def _narrow_bare_projection(func, args):
    """Name the non-sensitive columns when ``values()`` or ``values_list()`` is called with no fields.

    A projection without field names returns every column as plain dicts or tuples, which no
    attribute check can see afterwards.
    """
    if getattr(func, "__name__", "") not in _BARE_PROJECTION_ATTRS:
        return args
    if any(isinstance(arg, str) for arg in args):
        return args
    model = _projection_model(getattr(func, "__self__", None))
    if model is None:
        return args
    sensitive = _sensitive_field_names(model)
    if not sensitive:
        return args
    return tuple(field.name for field in model._meta.concrete_fields if field.name not in sensitive)


def _check_read_by_name(func, args, kwargs):
    """Refuse methods that read a field by name when that field, or the method itself, is sensitive."""
    from jinja2.exceptions import SecurityError

    name = getattr(func, "__name__", "")
    owner = getattr(func, "__self__", None)
    if name in ("get_sensitive_field", "with_sensitive_fields"):
        raise SecurityError(f"{name}() opts in to sensitive field values and cannot be called from a template.")
    if name == "serializable_value" and owner is not None:
        field_name = args[0] if args else kwargs.get("field_name")
        model = type(owner)
        if isinstance(field_name, str) and hasattr(model, "_meta") and field_name in _sensitive_field_names(model):
            raise SecurityError(f"{model._meta.label}.{field_name} is a sensitive field.")


def _unwrap_proxy(obj):
    """Return the model instance behind an ``ObjectProxy``, or ``obj`` itself."""
    if isinstance(obj, ObjectProxy):
        return obj._original_obj
    return obj


def _deny_sensitive_attribute(obj, attribute):
    """Raise ``SecurityError`` when ``attribute`` names a sensitive field of the model ``obj``."""
    from django.db.models import Model, QuerySet
    from django.db.models.manager import BaseManager
    from jinja2.exceptions import SecurityError

    if not isinstance(attribute, str):
        return
    target = _unwrap_proxy(obj)
    if attribute in ("get_sensitive_field", "with_sensitive_fields") and isinstance(
        target, (Model, BaseManager, QuerySet)
    ):
        raise SecurityError(f"{attribute}() opts in to sensitive field values and cannot be used in a template.")
    if isinstance(target, Model) and attribute in _sensitive_field_names(type(target)):
        raise SecurityError(f"{type(target)._meta.label}.{attribute} is a sensitive field.")


class WorkflowSandboxedContext(Context):
    """Template context that checks every call, including calls made through ``Context.call`` directly."""

    # Double-underscore names mirror Jinja's Context.call so a proxied keyword cannot collide.
    def call(__self, __obj, *args, **kwargs):  # noqa: B902 - mirrors Jinja's signature
        """Refuse unsafe calls and queryset calls that read or probe a sensitive field."""
        environment = __self.environment
        if getattr(environment, "sandboxed", False) and not environment.is_safe_callable(__obj):
            raise SecurityError(f"{__obj!r} is not safely callable")
        _check_read_by_name(__obj, args, kwargs)
        _check_queryset_call(__obj, args, kwargs)
        args = _narrow_bare_projection(__obj, args)
        return super().call(__obj, *args, **kwargs)


class WorkflowSandboxedEnvironment(ImmutableSandboxedEnvironment):
    """Jinja environment that blocks attribute escapes, secret-bearing models, and sensitive fields.

    Besides private attributes and secret-bearing models, it refuses reads and queryset lookups
    of fields that hold credentials (password hashes, API token keys, secret parameters), including
    lookups that reach those fields through related objects, and it keeps Django ORM internals
    out of templates. Real runs and Preview run both render with this environment.
    """

    context_class = WorkflowSandboxedContext

    def __init__(self, *args, **kwargs):
        """Build the sandbox and install the capped range global."""
        kwargs.setdefault("autoescape", False)
        super().__init__(*args, **kwargs)
        self.globals["range"] = _limited_range

    def is_safe_attribute(self, obj, attr, value):
        """Reject private attributes, secrets, sensitive models, and ORM internals."""
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Model, QuerySet
        from django.db.models.manager import BaseManager

        if attr.startswith("_") or attr in _DENIED_ATTRIBUTES:
            return False
        if attr == "key" and _is_token(obj):
            return False
        if _is_sensitive_object(obj):
            return False
        dangerous = _dangerous_types()
        if isinstance(obj, dangerous) or isinstance(value, dangerous):
            return False
        if isinstance(obj, type) and issubclass(obj, Model):
            return False
        if isinstance(value, type) and issubclass(value, Model):
            return False
        if isinstance(obj, ContentType) and attr in _CONTENT_TYPE_PIVOT_ATTRS:
            return False
        if isinstance(obj, (BaseManager, QuerySet)):
            if attr in _QUERYSET_WRITE_ATTRS:
                return False
            if attr in _queryset_stock_attrs() and attr not in _QUERYSET_SAFE_ATTRS:
                return False
        return super().is_safe_attribute(obj, attr, value)

    def is_safe_callable(self, obj):
        """Refuse callables owned by ORM internals."""
        if not super().is_safe_callable(obj):
            return False
        return not isinstance(getattr(obj, "__self__", None), _dangerous_types())

    def getattr(self, obj, attribute):
        """Refuse a sensitive field before Jinja resolves it (also covers the ``attr`` filter)."""
        _deny_sensitive_attribute(obj, attribute)
        return super().getattr(obj, attribute)

    def getitem(self, obj, argument):
        """Refuse a sensitive field reached by subscript (also covers ``map(attribute=...)``)."""
        _deny_sensitive_attribute(obj, argument)
        return super().getitem(obj, argument)


class SafeUser(dict):
    """Template view of a user: identity fields only, never a password or token."""

    def __getattr__(self, name):
        """Expose the allowlisted fields as attributes."""
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    @classmethod
    def from_user(cls, user):
        """Build a SafeUser from a Django user, or return one that was already safe."""
        if isinstance(user, cls):
            return user
        if user is None:
            return cls(
                id=None,
                username="",
                email="",
                first_name="",
                last_name="",
                full_name="",
                groups=[],
            )
        full_name = ""
        if hasattr(user, "get_full_name"):
            try:
                full_name = user.get_full_name() or ""
            except Exception:
                full_name = ""
        return cls(
            id=getattr(user, "pk", None),
            username=getattr(user, "username", "") or "",
            email=getattr(user, "email", "") or "",
            first_name=getattr(user, "first_name", "") or "",
            last_name=getattr(user, "last_name", "") or "",
            full_name=full_name,
            groups=_group_names(user),
        )


def _group_names(user):
    """Return group names without failing when the user has no group relation."""
    groups = getattr(user, "groups", None)
    if groups is None:
        return []
    if isinstance(groups, (list, tuple)):
        return [str(name) for name in groups]
    if hasattr(groups, "values_list"):
        try:
            return [str(name) for name in groups.values_list("name", flat=True)]
        except Exception:
            return []
    return []


def _prepare_context(ctx):
    """Copy a template context and replace any user object with SafeUser."""
    if not isinstance(ctx, Mapping):
        return ctx
    prepared = dict(ctx)
    if "user" in prepared:
        prepared["user"] = SafeUser.from_user(prepared.get("user"))
    return prepared


def get_jinja_environment(repo=None, *, strict=False):
    """Build a sandboxed Jinja environment with built-in filters and repo filters.

    ``strict=True`` uses ``StrictUndefined`` for builder validation and dry-run.
    Runtime rendering keeps Jinja's default ``Undefined`` so existing templates that
    mention an empty input still render.
    """
    env = WorkflowSandboxedEnvironment(undefined=StrictUndefined if strict else Undefined)
    env.filters.update(_get_builtin_filters())
    if repo and getattr(repo, "id", None):
        env.filters.update(_load_repo_filter_registry(repo))
    return env


def _render(value, ctx, repo=None, env=None, max_output=None):
    """Recursively render Jinja2 templates in strings, dicts, and lists."""
    env = env or get_jinja_environment(repo)
    ctx = _prepare_context(ctx)
    if isinstance(value, str):
        if ("{{" in value or "{%" in value) and len(value.encode("utf-8")) > TEMPLATE_SOURCE_LIMIT:
            raise ValueError("Template is longer than 10 kB.")
        rendered = env.from_string(value).render(ctx)
        if max_output and isinstance(rendered, str) and len(rendered) > max_output:
            return rendered[:max_output]
        return rendered
    if isinstance(value, dict):
        return {k: _render(v, ctx, repo=repo, env=env, max_output=max_output) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, ctx, repo=repo, env=env, max_output=max_output) for v in value]
    return value


def _alters_data(value):
    """Return True when ``value`` is a callable Django marks as mutating data."""
    if isinstance(value, (classmethod, staticmethod)):
        value = value.__func__
    return bool(getattr(value, "alters_data", False))


def _proxy_hides(original, name):
    """Return True when ``name`` must stay hidden because the wrapped object holds secrets.

    Jinja checks ``is_safe_attribute`` on the proxy, not on the wrapped object, so a picked user,
    token, or secret would otherwise expose every attribute that is not on the denied list.
    """
    if isinstance(name, str) and hasattr(type(original), "_meta"):
        if name in _sensitive_field_names(type(original)):
            return True
    if _is_user(original):
        # A picked user shows the same identity fields as the ``user`` context variable.
        return name not in _USER_IDENTITY_ATTRS
    return _is_sensitive_object(original)


def _is_user(obj):
    """Return True when ``obj`` is a user account."""
    for model in _sensitive_models():
        if model._meta.label_lower == "users.user" and isinstance(obj, model):
            return True
    return False


def _proxy_blocks(original, name):
    """Return True when a template must not reach ``name`` on the wrapped object.

    Private names and the sandbox's denied names are refused before the object is touched, so a
    descriptor such as a model's ``objects`` manager is never evaluated. Methods marked
    ``alters_data`` (``save``, ``delete``, ...) are refused from the class, without binding them.
    """
    if not isinstance(name, str) or name.startswith("_") or name in _DENIED_ATTRIBUTES:
        return True
    try:
        static = inspect.getattr_static(original, name)
    except AttributeError:
        return False
    return _alters_data(static)


class ObjectProxy(dict):
    """Dict-like view of a picked object for workflow templates.

    Holds ``id``, ``name``, ``slug``, ``description`` and ``__str__``, and falls back to the
    wrapped object for other attributes. ``str()`` is the primary key, as real runs expect.

    ``strict=False`` is real execution: a missing attribute is ``None``.
    ``strict=True`` is Preview run: a missing attribute raises, so Jinja's ``StrictUndefined``
    reports typos.

    Jinja's sandbox calls ``getattr`` before it checks ``is_safe_attribute``, so private,
    denied, and data-mutating attributes are refused here, before the wrapped object is read.
    """

    def __init__(self, obj_data, pk, original_obj, *, strict=False):
        """Store the display fields, the primary key, and the wrapped object."""
        super().__init__(obj_data)
        self._pk = pk
        self._original_obj = original_obj
        self._strict = strict

    def __str__(self):
        """Return the primary key, for backward compatibility with real runs."""
        return str(self._pk)

    def __getattr__(self, name):
        """Look up a display field, then a safe attribute of the wrapped object."""
        if _proxy_blocks(self._original_obj, name):
            raise AttributeError(name)
        if name in self:
            return self[name]
        _deny_sensitive_attribute(self._original_obj, name)
        if _proxy_hides(self._original_obj, name):
            raise AttributeError(name)
        if hasattr(self._original_obj, name):
            value = getattr(self._original_obj, name)
            if not _alters_data(value):
                return value
        elif not self._strict:
            # Fallback to None to avoid AttributeError
            return None
        raise AttributeError(name)

    def __getitem__(self, key):
        """Return a display field, or a safe attribute of the wrapped object."""
        try:
            return super().__getitem__(key)
        except KeyError:
            pass
        if not _proxy_blocks(self._original_obj, key) and not _proxy_hides(self._original_obj, key):
            try:
                return self.__getattr__(key)
            except AttributeError:
                pass
            if not self._strict:
                return None
        raise KeyError(key)


def build_object_proxy(obj, *, strict=False):
    """Wrap a model instance for templates. ``strict=True`` is used by Preview run."""
    obj_data = {
        "id": str(obj.pk) if strict else obj.pk,
        "name": getattr(obj, "name", str(obj)),
        "slug": getattr(obj, "slug", None),
        "description": getattr(obj, "description", None),
        "__str__": str(obj),  # Default string representation
    }
    return ObjectProxy(obj_data, obj.pk, obj, strict=strict)


def _build_enhanced_inputs_context(workflow, inputs):
    """Build enhanced inputs context with object properties."""
    enhanced_inputs = {}

    for key, value in inputs.items():
        if not value:
            enhanced_inputs[key] = value
            continue

        # Try to resolve object and add its properties
        try:
            from .models import WorkflowInput

            wi = WorkflowInput.objects.get(workflow=workflow, key=key)
            if wi.content_type:
                model = wi.content_type.model_class()
                obj = model.objects.get(pk=value)

                enhanced_inputs[key] = build_object_proxy(obj)
            else:
                # Non-object field, just use the value
                enhanced_inputs[key] = value
        except Exception:
            # Fall back to just the value if resolution fails
            enhanced_inputs[key] = value

    return enhanced_inputs


def _wait_for_awx_completion(awx_run, workflow_run, max_wait_seconds=3600, *, phase="", step=""):
    """Wait for AWX job to complete and return final status with artifacts."""
    poll_seconds = int(get_setting("awx_poll_seconds", 5) or 5)
    waited = 0

    while waited < max_wait_seconds:
        # Refresh from database to get latest status
        awx_run.refresh_from_db()

        if awx_run.status in {"successful", "failed", "error", "canceled"}:
            status_level = (
                "ERROR"
                if awx_run.status in {"failed", "error"}
                else ("WARNING" if awx_run.status == "canceled" else "INFO")
            )
            append_log(
                workflow_run,
                f"AWX job {awx_run.job_id} completed with status: {awx_run.status}",
                level=status_level,
                phase=phase,
                step=step,
            )

            # Extract artifacts from raw payload
            artifacts = None
            if awx_run.raw and isinstance(awx_run.raw, dict):
                artifacts = awx_run.raw.get("artifacts")

            workflow_run.save()
            return awx_run.status, artifacts

        time.sleep(poll_seconds)
        waited += poll_seconds

        if waited % 60 == 0:  # Log every minute
            append_log(
                workflow_run,
                f"Still waiting for AWX job {awx_run.job_id} (waited {waited}s)...",
                level="DEBUG",
                phase=phase,
                step=step,
            )
            workflow_run.save()

    append_log(
        workflow_run,
        f"Timeout waiting for AWX job {awx_run.job_id} after {max_wait_seconds}s",
        level="ERROR",
        phase=phase,
        step=step,
    )
    workflow_run.save()
    return "timeout", None


def run_workflow(workflow, user, inputs: dict, workflow_run=None) -> WorkflowRun:
    """Start workflow execution asynchronously and return WorkflowRun immediately."""
    from .tasks import execute_workflow_task

    # Safety check: ensure workflow is enabled (unless show_disabled is True)
    if not _should_show_workflow(workflow):
        raise ValueError(f"Cannot execute disabled workflow '{workflow.name}' (key: {workflow.key})")

    from .run_permissions import can_run

    if not can_run(user):
        raise ValueError(f"User '{user}' does not have permission to execute workflows")

    if not can_run(user, workflow):
        raise ValueError(f"User '{user}' does not have permission to this workflow.")

    # Change freeze backstop: nothing starts inside a freeze unless the run carries an override
    # that its requester may still use. Callers check first; this catches anything they miss.
    from .freezes import FreezeBlocked, block_run, check_launch, check_run

    if workflow_run is None:
        decision = check_launch(workflow, user)
        if decision.blocked:
            raise FreezeBlocked(decision)
    else:
        decision = check_run(workflow_run)
        if decision.blocked:
            block_run(workflow_run, decision, when="when it was about to start")
            raise FreezeBlocked(decision)

    # Use provided workflow_run or create a new one
    if workflow_run is None:
        workflow_run = WorkflowRun.objects.create(workflow=workflow, requested_by=user, inputs=inputs, status="running")
    else:
        # Status is already set by caller (view) - don't override
        pass

    # Queue the entire workflow for background execution
    execute_workflow_task.delay(workflow_run.pk)

    return workflow_run


def _get_phase_results(workflow_run):
    """Return normalized phase_results structure."""
    phase_results = workflow_run.phase_results if isinstance(workflow_run.phase_results, dict) else {}
    for phase in ("pre", "main", "post"):
        phase_results.setdefault(phase, {"executed": False, "any_failed": False, "results": {}})
    return phase_results


def _build_execution_context(workflow_run, enhanced_inputs, phase_results):
    """Build execution context and preload previously stored phase results."""
    ctx = {
        "inputs": enhanced_inputs,
        "results": {},
        "last": None,
        "user": SafeUser.from_user(workflow_run.requested_by),
        "phase_results": phase_results,
        "phases": phase_results,
    }

    for phase in ("pre", "main", "post"):
        phase_data = phase_results.get(phase, {})
        for action_name, action_result in (phase_data.get("results") or {}).items():
            ctx["results"][action_name] = action_result
            ctx["last"] = {"name": action_name, **action_result}

    return ctx


def _make_json_safe(value):
    """Convert runtime values to JSON-safe data for persistence and templating."""
    if isinstance(value, Mapping):
        return {str(key): _make_json_safe(item) for key, item in value.items()}

    if isinstance(value, (list, tuple, set)):
        return [_make_json_safe(item) for item in value]

    try:
        return json.loads(json.dumps(value, cls=DjangoJSONEncoder))
    except TypeError:
        return str(value)


def _run_action_with_context(action, ctx, workflow_run):
    """Execute one action and return normalized result payload."""
    repo = workflow_run.workflow.source_repo
    if action.action_type == "nautobot":
        params = _render(action.with_vars or {}, ctx, repo=repo)
        ret = _run_nautobot_script(action, params, workflow_run, repo)

        return _make_json_safe({"status": "success", "return_value": ret})

    if action.action_type == "awx":
        params = _render(action.awx_extra_vars or {}, ctx, repo=repo)
        awx_run = _run_awx_action(action, params, workflow_run)
        append_log(
            workflow_run,
            f"Action '{action.name}' launched AWX job {awx_run.job_id}, waiting for completion...",
            level="INFO",
            phase=getattr(action, "phase", ""),
            step=getattr(action, "name", ""),
        )
        workflow_run.save(update_fields=["log", "log_index"])

        final_status, artifacts = _wait_for_awx_completion(
            awx_run, workflow_run, phase=getattr(action, "phase", ""), step=action.name
        )
        if final_status == "successful":
            return _make_json_safe({"status": "success", "return_value": artifacts})

        return _make_json_safe(
            {
                "status": "failed",
                "return_value": None,
                "error": f"AWX job {final_status}",
            }
        )

    raise RuntimeError(f"Unsupported action type: {action.action_type}")


def _record_step_progress(workflow_run, phase, results, any_failed, current=None):
    """Save the steps finished so far, so the run page can show them while the phase is still going.

    ``current`` is the step that is starting now. The phase's ``executed`` flag is left as it
    was: only a finished phase sets it, and scheduled runs rely on that flag. Failing to save
    this progress never stops the run.
    """
    try:
        stored = getattr(workflow_run, "phase_results", None)
        stored = stored if isinstance(stored, dict) else {}
        previous = stored.get(phase) if isinstance(stored.get(phase), dict) else {}
        stored[phase] = {
            **previous,
            "executed": bool(previous.get("executed")),
            "any_failed": any_failed,
            "results": dict(results),
            "current": current,
        }
        workflow_run.phase_results = stored
        workflow_run.save(update_fields=["phase_results", "code_used"])
    except Exception:
        logger.warning("Could not save step progress for run %s", getattr(workflow_run, "pk", ""), exc_info=True)


def _execute_phase_actions(workflow_run, ctx, phase, fail_fast=False):
    """Execute all actions for one phase and return summary data."""
    phase_results = {}
    any_failed = False
    env = get_jinja_environment(workflow_run.workflow.source_repo)

    actions = workflow_run.workflow.actions.filter(phase=phase).order_by("order", "id")

    verbose = is_verbose_debug_log(workflow_run)
    append_log(workflow_run, f"[{phase}] Executing {actions.count()} action(s)", level="INFO", phase=phase)
    workflow_run.save(update_fields=["log", "log_index"])
    block_decisions = {}
    for action in actions:
        action_block = (getattr(action, "block", "") or "").strip()
        action_block_when = (getattr(action, "block_when", "") or "").strip()
        if action_block and action_block_when:
            bkey = (action_block, action_block_when)
            if bkey not in block_decisions:
                try:
                    rendered_block_when = env.from_string(action_block_when).render(_prepare_context(ctx))
                    block_ok = str(rendered_block_when).strip().lower() in ("true", "1", "yes", "on", "y")
                    block_decisions[bkey] = (block_ok, None)
                    if not block_ok:
                        append_log(
                            workflow_run,
                            f"[{phase}] Skipped block '{action_block}' (when={action_block_when!r} → False)",
                            level="INFO",
                            phase=phase,
                        )
                        workflow_run.save(update_fields=["log", "log_index"])
                except Exception as exc:
                    block_decisions[bkey] = (False, exc)
                    append_log(
                        workflow_run,
                        f"[{phase}] Block '{action_block}' failed while evaluating when: {exc}",
                        level="ERROR",
                        phase=phase,
                    )
                    workflow_run.save(update_fields=["log", "log_index"])
            block_ok, block_exc = block_decisions[bkey]
            if block_exc is not None:
                any_failed = True
                result = {
                    "status": "failed",
                    "return_value": None,
                    "error": str(block_exc),
                    "error_type": type(block_exc).__name__,
                    "block": action_block,
                }
                ctx["results"][action.name] = result
                phase_results[action.name] = result
                _record_step_progress(workflow_run, phase, phase_results, any_failed)
                if fail_fast:
                    break
                continue
            if not block_ok:
                result = {
                    "status": "skipped",
                    "return_value": None,
                    "block": action_block,
                    "block_skipped": True,
                    "block_when": action_block_when,
                }
                ctx["results"][action.name] = result
                phase_results[action.name] = result
                _record_step_progress(workflow_run, phase, phase_results, any_failed)
                continue
        cond = (action.when or "").strip() or "true"
        try:
            rendered_when = env.from_string(cond).render(_prepare_context(ctx))
        except Exception as exc:
            any_failed = True
            result = {"status": "failed", "return_value": None, "error": str(exc), "error_type": type(exc).__name__}
            append_log(
                workflow_run,
                f"[{phase}] Action '{action.name}' failed while evaluating when: {exc}",
                level="ERROR",
                phase=phase,
                step=getattr(action, "name", ""),
            )
            workflow_run.save(update_fields=["log", "log_index"])
            ctx["results"][action.name] = result
            ctx["last"] = {"name": action.name, **result}
            phase_results[action.name] = result
            _record_step_progress(workflow_run, phase, phase_results, any_failed)
            if fail_fast and any_failed:
                break
            continue
        should = str(rendered_when).lower() in ("true", "1", "yes", "on", "y")
        if not should:
            append_log(
                workflow_run,
                f"[{phase}] Skipped action '{action.name}' (when={cond!r} → False)",
                level="INFO",
                phase=phase,
                step=getattr(action, "name", ""),
            )
            workflow_run.save(update_fields=["log", "log_index"])
            result = {"status": "skipped", "return_value": None}
            # Later conditions can test results.<name>.status == "skipped".
            ctx["results"][action.name] = result
            phase_results[action.name] = result
            _record_step_progress(workflow_run, phase, phase_results, any_failed)
            continue

        _record_step_progress(workflow_run, phase, phase_results, any_failed, current=action.name)
        append_log(
            workflow_run,
            f"[{phase}] Starting action '{action.name}' ({action.action_type})",
            level="INFO",
            phase=phase,
            step=getattr(action, "name", ""),
        )
        workflow_run.save(update_fields=["log", "log_index"])

        try:
            result = _run_action_with_context(action, ctx, workflow_run)
            if verbose:
                append_log(
                    workflow_run,
                    f"[{phase}] Action '{action.name}' results: {json.dumps(result, default=str)}",
                    level="DEBUG",
                    phase=phase,
                    step=getattr(action, "name", ""),
                )
                workflow_run.save(update_fields=["log", "log_index"])
            if result.get("status") != "success":
                any_failed = True
                # Normal runs omit full step results (Q17); a failure always says why.
                reason = f": {result['error']}" if result.get("error") else ""
                append_log(
                    workflow_run,
                    f"[{phase}] Action '{action.name}' ended {result.get('status')}{reason}",
                    level="ERROR",
                    phase=phase,
                    step=getattr(action, "name", ""),
                )
                workflow_run.save(update_fields=["log", "log_index"])
        except Exception as exc:
            any_failed = True
            result = {"status": "failed", "return_value": None, "error": str(exc), "error_type": type(exc).__name__}
            append_log(
                workflow_run,
                f"[{phase}] Action '{action.name}' failed: {exc}\n{traceback.format_exc()}",
                level="ERROR",
                phase=phase,
                step=getattr(action, "name", ""),
            )
            workflow_run.save(update_fields=["log", "log_index"])

        ctx["results"][action.name] = result
        ctx["last"] = {"name": action.name, **result}
        phase_results[action.name] = result
        _record_step_progress(workflow_run, phase, phase_results, any_failed)

        if fail_fast and any_failed:
            break

    return {"any_failed": any_failed, "results": phase_results}


def run_pre_actions_for_scheduled_run(workflow_run):
    """Execute pre-actions at scheduling time and persist results.

    Raises RuntimeError if pre-actions fail.
    """
    phase_results = _get_phase_results(workflow_run)
    if phase_results.get("pre", {}).get("executed"):
        return phase_results["pre"]

    enhanced_inputs = _build_enhanced_inputs_context(workflow_run.workflow, workflow_run.inputs)
    ctx = _build_execution_context(workflow_run, enhanced_inputs, phase_results)

    code_used.start(workflow_run)
    token = code_used.bind(workflow_run)
    try:
        summary = _execute_phase_actions(workflow_run, ctx, phase="pre", fail_fast=True)
    finally:
        code_used.unbind(token)
    phase_results["pre"] = {
        "executed": True,
        "executed_at": timezone.now().isoformat(),
        "any_failed": summary["any_failed"],
        "results": summary["results"],
    }

    workflow_run.phase_results = phase_results
    workflow_run.save(update_fields=["phase_results", "log", "log_index", "user_log", "code_used"])

    if summary["any_failed"]:
        raise RuntimeError("Pre-actions failed; scheduled workflow execution was not created.")

    return phase_results["pre"]


def _run_workflow_synchronous(workflow_run) -> WorkflowRun:
    """Execute a workflow synchronously with the inputs from the WorkflowRun."""
    token = code_used.bind(workflow_run)
    try:
        return _run_workflow_body(workflow_run)
    finally:
        code_used.unbind(token)


def _run_workflow_body(workflow_run) -> WorkflowRun:
    """The body of ``_run_workflow_synchronous``, with filter calls recorded on the run."""
    # Safety check: ensure workflow is still enabled before execution (unless show_disabled is True)
    if not _should_show_workflow(workflow_run.workflow):
        workflow_run.status = "failed"
        append_log(
            workflow_run,
            f"ERROR: Cannot execute disabled workflow '{workflow_run.workflow.name}' (key: {workflow_run.workflow.key})",
            level="ERROR",
        )
        workflow_run.finished = timezone.now()
        workflow_run.save()
        return workflow_run

    # Record what is about to run: a scheduled run executes whatever is published now (Q19).
    record_definition(workflow_run)
    code_used.start(workflow_run)
    workflow_run.save(update_fields=["revision", "revision_number", "definition_snapshot", "code_used"])

    # Build enhanced inputs context with object properties. Normal runs omit the inputs dump
    # from the Debug Log (Q17); verbose mode (or a debug re-run) records it redacted at DEBUG.
    enhanced_inputs = _build_enhanced_inputs_context(workflow_run.workflow, workflow_run.inputs)
    if is_verbose_debug_log(workflow_run):
        from . import redaction

        sensitive_keys = redaction.sensitive_input_keys(run=workflow_run)
        lines = [
            f"  {key}: {type(val).__name__} = {redaction.REDACTED!r}"
            if redaction.is_secret_key(key, sensitive_keys) and val not in (None, "")
            else f"  {key}: {type(val).__name__} = {val!r}"
            for key, val in enhanced_inputs.items()
        ]
        append_log(
            workflow_run,
            "Verbose inputs context:\n" + ("\n".join(lines) if lines else "  (none)"),
            level="DEBUG",
            phase="inputs",
        )
        workflow_run.save(update_fields=["log", "log_index"])

    phase_results = _get_phase_results(workflow_run)
    ctx = _build_execution_context(workflow_run, enhanced_inputs, phase_results)

    try:
        # Run pre-actions at execution time only if not already done at scheduling time.
        if not phase_results.get("pre", {}).get("executed"):
            pre_summary = _execute_phase_actions(workflow_run, ctx, phase="pre", fail_fast=True)
            phase_results["pre"] = {
                "executed": True,
                "executed_at": timezone.now().isoformat(),
                "any_failed": pre_summary["any_failed"],
                "results": pre_summary["results"],
            }
            if pre_summary["any_failed"]:
                workflow_run.status = "failed"
                append_log(
                    workflow_run,
                    "Pre-actions failed; main workflow actions were not executed.",
                    level="ERROR",
                    phase="pre",
                )
                workflow_run.finished = timezone.now()
                workflow_run.phase_results = phase_results
                workflow_run.save(update_fields=["status", "finished", "log", "log_index", "phase_results"])
                return workflow_run

        main_summary = _execute_phase_actions(workflow_run, ctx, phase="main", fail_fast=False)
        phase_results["main"] = {
            "executed": True,
            "executed_at": timezone.now().isoformat(),
            "any_failed": main_summary["any_failed"],
            "results": main_summary["results"],
        }

        # Post-actions always run and are non-blocking for final workflow status.
        post_summary = _execute_phase_actions(workflow_run, ctx, phase="post", fail_fast=False)
        phase_results["post"] = {
            "executed": True,
            "executed_at": timezone.now().isoformat(),
            "any_failed": post_summary["any_failed"],
            "results": post_summary["results"],
        }

        workflow_run.status = "success" if not main_summary["any_failed"] else "failed"
        if post_summary["any_failed"]:
            append_log(
                workflow_run,
                "Warning: one or more post-actions failed (non-blocking).",
                level="WARNING",
                phase="post",
            )
            append_log(workflow_run, "Warning: one or more post-actions failed.", debug=False, user=True)

        workflow_run.finished = timezone.now()
        workflow_run.phase_results = phase_results
        workflow_run.save(update_fields=["status", "finished", "log", "log_index", "user_log", "phase_results"])
        return workflow_run

    except Exception as exc:
        workflow_run.status = "failed"
        append_log(workflow_run, f"ERROR: {exc}\n{traceback.format_exc()}", level="ERROR")
        workflow_run.finished = timezone.now()
        workflow_run.phase_results = phase_results
        workflow_run.save(update_fields=["status", "finished", "log", "log_index", "phase_results"])
        return workflow_run


def _run_nautobot_script(action, params, run, repo):
    """Load and execute an action script from the temp package, then record the code it used."""
    seen = {}
    before = code_used.snapshot_modules()
    try:
        return _run_nautobot_script_body(action, params, run, repo, seen)
    finally:
        if "content" in seen and "pkg_root" in seen:
            code_used.record_script_step(
                run, action, action.script_path.lstrip("/"), seen["content"], seen["pkg_root"], before
            )


def _run_nautobot_script_body(action, params, run, repo, seen):
    """Load and execute an action script from the temp package.

    ``seen`` is filled with the script's stored text and the package folder, for ``code_used``.
    """
    if not repo or not getattr(repo, "id", None):
        raise RuntimeError("Workflow has no source_repo; cannot run script action")

    # Get script from WorkflowHelper via the action's script_path
    script_path = action.script_path.lstrip("/")
    try:
        from .models import WorkflowHelper

        seen["content"] = getattr(
            _get_internal_manager(WorkflowHelper).get(source_repo=repo, file_path=script_path), "content", None
        )
    except WorkflowHelper.DoesNotExist:
        raise RuntimeError(f"Script not found in repository: {script_path}")

    # --- helpers (local to keep this function self-contained) ---
    def _ensure_pkg_chain(path: pathlib.Path, pkg_root: pathlib.Path) -> None:
        """Make every parent dir under pkg_root a Python package."""
        cur = path.parent
        while True:
            init = cur / "__init__.py"
            if not init.exists():
                try:
                    cur.mkdir(parents=True, exist_ok=True)
                    init.write_text("# auto-generated package\n")
                except Exception:
                    break
            if cur == pkg_root:
                break
            cur = cur.parent

    def _debug_tree(root: pathlib.Path) -> str:
        try:
            return "\n".join(p.relative_to(root).as_posix() for p in sorted(root.rglob("*.py")))
        except Exception:
            return "<unavailable>"

    # --- materialize helpers + compute module/file paths ---
    pkg_root = pathlib.Path(_materialize_repo_package(repo))  # ensures helpers like scripts/lib/utils.py are copied
    seen["pkg_root"] = pkg_root
    pkg_root_str = str(pkg_root)
    if pkg_root_str not in sys.path:
        sys.path.insert(0, pkg_root_str)
    rel_path = pathlib.Path(action.script_path.lstrip("/"))  # e.g. scripts/actions/do_thing.py
    file_path = pkg_root / rel_path
    module_name = rel_path.with_suffix("").as_posix().replace("/", ".")
    _clear_temp_package_modules(*rel_path.parts[:1])

    # Ensure package dirs exist (scripts/, scripts/lib/, …)
    _ensure_pkg_chain(file_path, pkg_root)

    # Fresh import from this exact file path to avoid stale sys.modules entries
    # (We purposely do not rely on a prior import of the same module name.)
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        append_log(
            run,
            f"[loader] Unable to create spec for {module_name} at {file_path}"
            f"\n[loader] package root: {pkg_root}"
            f"\n[loader] tree:\n{_debug_tree(pkg_root)}",
            level="ERROR",
            phase=getattr(action, "phase", ""),
            step=getattr(action, "name", ""),
        )
        raise RuntimeError(f"Unable to load spec for {module_name} at {file_path}")

    try:
        mod = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = mod
        spec.loader.exec_module(mod)  # type: ignore[attr-defined]
    except Exception as exc:
        append_log(
            run,
            f"[loader] exec_module failed for {module_name} at {file_path}: {exc}"
            f"\n[loader] package root: {pkg_root}"
            f"\n[loader] tree:\n{_debug_tree(pkg_root)}"
            f"\n{traceback.format_exc()}",
            level="ERROR",
            phase=getattr(action, "phase", ""),
            step=getattr(action, "name", ""),
        )
        raise

    # Sanity check: require run(params)
    if not hasattr(mod, "run"):
        raise RuntimeError(f"{action.script_path} must define run(params)")

    # Execute and return the script's return value, capturing and streaming print() output.
    # This allows the run-detail polling endpoint to display user_log updates during execution.
    class _LiveUserLogWriter(io.TextIOBase):
        """File-like sink that streams stdout/stderr into WorkflowRun.user_log."""

        def __init__(self, workflow_run, flush_interval_seconds=1.0):
            self.workflow_run = workflow_run
            self.flush_interval_seconds = flush_interval_seconds
            self._pending = []
            self._last_flush = time.monotonic()

        def writable(self):
            return True

        def write(self, s):
            if not s:
                return 0

            self._pending.append(s)
            now = time.monotonic()
            # Flush frequently on newline boundaries, or after a short interval.
            if "\n" in s or (now - self._last_flush) >= self.flush_interval_seconds:
                self.flush()
            return len(s)

        def flush(self):
            if not self._pending:
                return

            chunk = "".join(self._pending)
            self._pending = []
            append_user_output(self.workflow_run, chunk)
            try:
                self.workflow_run.save(update_fields=["user_log"])
            except Exception as exc:
                append_log(
                    self.workflow_run,
                    f"Failed to stream WorkflowRun.user_log: {exc}",
                    level="WARNING",
                    phase=getattr(action, "phase", ""),
                    step=getattr(action, "name", ""),
                )
            self._last_flush = time.monotonic()

    live_writer = _LiveUserLogWriter(run)

    try:
        with contextlib.redirect_stdout(live_writer), contextlib.redirect_stderr(live_writer):
            ret = mod.run(params)
    finally:
        # Ensure any trailing output without newline is persisted.
        live_writer.flush()

    # Parameter names only: their values are inputs, which normal runs no longer dump (Q17).
    names = ", ".join(sorted(str(name) for name in params)) if isinstance(params, Mapping) else ""
    append_log(
        run,
        f"Executed {module_name}.run() with parameters: {names or 'none'}",
        level="INFO",
        phase=getattr(action, "phase", ""),
        step=getattr(action, "name", ""),
    )
    return ret


def _awx_integration():
    """Get the AWX external integration from Nautobot configuration."""
    name = get_setting("awx_external_integration_name", "AWX")
    return ExternalIntegration.objects.get(name=name)


def parse_awx_auth(integ: ExternalIntegration):
    """Parse AWX integration credentials."""
    if integ.secrets_group:
        try:
            result = (
                integ.secrets_group.get_secret_value(
                    access_type=SecretsGroupAccessTypeChoices.TYPE_GENERIC,
                    secret_type=SecretsGroupSecretTypeChoices.TYPE_USERNAME,
                ),
                integ.secrets_group.get_secret_value(
                    access_type=SecretsGroupAccessTypeChoices.TYPE_GENERIC,
                    secret_type=SecretsGroupSecretTypeChoices.TYPE_PASSWORD,
                ),
            )
            return result
        except SecretsGroupAssociation.DoesNotExist:
            return None


def _run_awx_action(action, extra_vars, run):
    """Execute an AWX job template and create an AwxRun record."""
    integ = _awx_integration()
    url = integ.remote_url.rstrip("/")
    verify = integ.verify_ssl
    username, password = parse_awx_auth(integ)

    resp = requests.post(
        f"{url}/api/v2/job_templates/{action.awx_template_id}/launch/",
        json={"extra_vars": extra_vars},
        auth=(username, password) if username and password else None,
        verify=verify,
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    job_id = data.get("job") or data.get("id")
    job_url = f"{url}/#/jobs/playbook/{job_id}"
    awx_run = AwxRun.objects.create(
        workflow_run=run,
        template_id=action.awx_template_id,
        job_id=job_id,
        url=job_url,
        status="pending",
        raw=data,
    )

    # Start the polling task to monitor job status
    from .tasks import poll_awx_job

    poll_awx_job.delay(awx_run.pk)

    code_used.note_awx(run, action, job_id, action.awx_template_id, job_url)
    append_log(
        run,
        f"Launched AWX template {action.awx_template_id} as job {job_id}",
        level="INFO",
        phase=getattr(action, "phase", ""),
        step=getattr(action, "name", ""),
    )
    append_log(run, f"Ansible playbook '{action.name}' has been launched (Job ID: {job_id})", debug=False, user=True)
    run.save(update_fields=["log", "log_index", "user_log", "code_used"])
    return awx_run  # Return the AwxRun object for monitoring
