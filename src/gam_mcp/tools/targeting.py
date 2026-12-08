"""Custom targeting tools: exclude a key-value from an advertiser's line items.

A line item's ``targeting.customTargeting`` is a ``CustomCriteriaSet`` with
``logicalOperator: OR`` whose children are ``CustomCriteriaSet``s with
``logicalOperator: AND`` (the "branches"); a branch holds ``CustomCriteria``
(key-values) and other criteria such as audience segments. Ad Manager enforces
this two-level shape for line items.

The edit is made in place on the objects read from the API, so every child we
do not touch is sent back exactly as it was read.
"""

import logging
from typing import Iterable, Optional

from ..client import get_gam_client
from ..utils import fetch_all_pages, safe_get

logger = logging.getLogger(__name__)

# The four statuses ad ops filters on: running or upcoming line items.
ACTIVE_LINE_ITEM_STATUSES = ("DELIVERING", "READY", "INACTIVE", "PAUSED")

# Keep PQL "IN (...)" lists to a sane length.
ID_CHUNK = 400

IS_NOT = "IS_NOT"

ACTION_VALUE_ADDED = "value_added"
ACTION_RULE_CREATED = "rule_created"
ACTION_UNCHANGED = "unchanged"
ACTION_FAILED = "failed"


class UnsupportedTargeting(ValueError):
    """The custom targeting is not the OR-of-AND shape this tool edits."""


# =============================================================================
# Node helpers
# =============================================================================

def _type_name(node) -> Optional[str]:
    """The SOAP type of a criteria node: CustomCriteriaSet, CustomCriteria, ...

    Zeep objects carry their (derived) type; dicts built here carry xsi_type.
    Plain dicts without either are recognised by their fields.
    """
    xsd_type = getattr(node, '_xsd_type', None)
    if xsd_type is not None and getattr(xsd_type, 'name', None):
        return xsd_type.name
    if type(node) is dict:
        if node.get('xsi_type'):
            return node['xsi_type']
        if 'logicalOperator' in node:
            return 'CustomCriteriaSet'
        if 'keyId' in node:
            return 'CustomCriteria'
    return None


def _is_set(node, operator: str) -> bool:
    return _type_name(node) == 'CustomCriteriaSet' and safe_get(node, 'logicalOperator') == operator


def _children(node) -> list:
    children = safe_get(node, 'children')
    return children if children is not None else []


def _set_field(node, key: str, value) -> None:
    if type(node) is dict:
        node[key] = value
    else:
        setattr(node, key, value)


def _new_criteria(key_id: int, value_id: int) -> dict:
    return {'xsi_type': 'CustomCriteria', 'keyId': key_id, 'valueIds': [value_id], 'operator': IS_NOT}


def _new_branch(children: list) -> dict:
    return {'xsi_type': 'CustomCriteriaSet', 'logicalOperator': 'AND', 'children': children}


def _new_root(branches: list) -> dict:
    return {'xsi_type': 'CustomCriteriaSet', 'logicalOperator': 'OR', 'children': branches}


def _ids(values) -> list:
    return [int(v) for v in (values or [])]


# =============================================================================
# The edit
# =============================================================================

def _branches(custom_targeting) -> list:
    """The AND branches of an OR root, or raise UnsupportedTargeting."""
    if not _is_set(custom_targeting, 'OR'):
        raise UnsupportedTargeting(
            "custom targeting is not an OR set of AND sets; edit this line item in the UI"
        )
    branches = _children(custom_targeting)
    for branch in branches:
        if not _is_set(branch, 'AND'):
            raise UnsupportedTargeting(
                "custom targeting has an OR branch that is not an AND set; edit this line item in the UI"
            )
    return branches


def _exclude_in_branch(branch, key_id: int, value_id: int) -> str:
    """Make one AND branch exclude the value. Returns the action taken."""
    rules = [
        child for child in _children(branch)
        if _type_name(child) == 'CustomCriteria'
        and int(safe_get(child, 'keyId', 0) or 0) == key_id
        and safe_get(child, 'operator') == IS_NOT
    ]
    if any(value_id in _ids(safe_get(rule, 'valueIds')) for rule in rules):
        return ACTION_UNCHANGED
    if rules:
        rule = rules[0]
        value_ids = safe_get(rule, 'valueIds')
        if value_ids is None:
            _set_field(rule, 'valueIds', [value_id])
        else:
            value_ids.append(value_id)
        return ACTION_VALUE_ADDED
    children = safe_get(branch, 'children')
    if children is None:
        _set_field(branch, 'children', [_new_criteria(key_id, value_id)])
    else:
        children.append(_new_criteria(key_id, value_id))
    return ACTION_RULE_CREATED


def apply_exclusion(line_item, key_id: int, value_id: int) -> str:
    """Make every branch of a line item's custom targeting exclude the value.

    Mutates the line item in place. Returns value_added, rule_created or
    unchanged; raises UnsupportedTargeting for shapes it does not edit.
    """
    targeting = safe_get(line_item, 'targeting')
    if targeting is None:
        raise UnsupportedTargeting("line item has no targeting")

    custom_targeting = safe_get(targeting, 'customTargeting')
    if custom_targeting is None:
        _set_field(targeting, 'customTargeting', _new_root([_new_branch([_new_criteria(key_id, value_id)])]))
        return ACTION_RULE_CREATED

    branches = _branches(custom_targeting)
    if not branches:
        root_children = safe_get(custom_targeting, 'children')
        new_branch = _new_branch([_new_criteria(key_id, value_id)])
        if root_children is None:
            _set_field(custom_targeting, 'children', [new_branch])
        else:
            root_children.append(new_branch)
        return ACTION_RULE_CREATED

    actions = [_exclude_in_branch(branch, key_id, value_id) for branch in branches]
    if ACTION_RULE_CREATED in actions:
        return ACTION_RULE_CREATED
    if ACTION_VALUE_ADDED in actions:
        return ACTION_VALUE_ADDED
    return ACTION_UNCHANGED


# =============================================================================
# Rendering, with names resolved in batches
# =============================================================================

def _walk_custom_criteria(node) -> Iterable:
    if node is None:
        return
    if _type_name(node) == 'CustomCriteria':
        yield node
    elif _type_name(node) == 'CustomCriteriaSet':
        for child in _children(node):
            yield from _walk_custom_criteria(child)


def _chunks(items: list, size: int = ID_CHUNK):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class NameResolver:
    """Key and value names by ID, fetched in batches and cached."""

    def __init__(self, client):
        self._service = client.get_service('CustomTargetingService')
        self._client = client
        self.keys: dict[int, str] = {}
        self.values: dict[int, str] = {}

    def add_key(self, key_id: int, name: str) -> None:
        self.keys[int(key_id)] = name

    def add_value(self, value_id: int, name: str) -> None:
        self.values[int(value_id)] = name

    def load(self, custom_targetings: Iterable) -> None:
        """Fetch names for every key and value ID in these criteria sets."""
        values_by_key: dict[int, set[int]] = {}
        for custom_targeting in custom_targetings:
            for criteria in _walk_custom_criteria(custom_targeting):
                key_id = safe_get(criteria, 'keyId')
                if key_id is None:
                    continue
                values_by_key.setdefault(int(key_id), set()).update(_ids(safe_get(criteria, 'valueIds')))

        missing_keys = sorted(k for k in values_by_key if k not in self.keys)
        for chunk in _chunks(missing_keys):
            statement = self._client.create_statement().Where(f"id IN ({', '.join(map(str, chunk))})")
            for key in fetch_all_pages(self._service.getCustomTargetingKeysByStatement, statement):
                self.add_key(safe_get(key, 'id'), safe_get(key, 'name'))

        missing_values = {k: sorted(v - self.values.keys()) for k, v in values_by_key.items()}
        for key_id, value_ids in missing_values.items():
            for chunk in _chunks(value_ids):
                statement = self._client.create_statement().Where(
                    f"customTargetingKeyId = {int(key_id)} AND id IN ({', '.join(map(str, chunk))})"
                )
                for value in fetch_all_pages(self._service.getCustomTargetingValuesByStatement, statement):
                    self.add_value(safe_get(value, 'id'), safe_get(value, 'name'))

    def key(self, key_id) -> str:
        return self.keys.get(int(key_id)) or str(key_id)

    def value(self, value_id) -> str:
        return self.values.get(int(value_id)) or str(value_id)


_OPERATOR_TEXT = {"IS": "is any of", "IS_NOT": "is none of"}


def _render_node(node, names: NameResolver) -> str:
    kind = _type_name(node)
    if kind == 'CustomCriteria':
        operator = safe_get(node, 'operator')
        values = ", ".join(names.value(v) for v in _ids(safe_get(node, 'valueIds')))
        return f"{names.key(safe_get(node, 'keyId'))} {_OPERATOR_TEXT.get(operator, operator)} {values}"
    if kind == 'AudienceSegmentCriteria':
        operator = safe_get(node, 'operator')
        segments = ", ".join(str(s) for s in safe_get(node, 'audienceSegmentIds') or [])
        return f"audience segment {_OPERATOR_TEXT.get(operator, operator)} {segments}"
    if kind == 'CmsMetadataCriteria':
        operator = safe_get(node, 'operator')
        ids = ", ".join(str(s) for s in safe_get(node, 'cmsMetadataValueIds') or [])
        return f"CMS metadata {operator} {ids}"
    if kind == 'CustomCriteriaSet':
        return render_custom_targeting(node, names)
    return kind or "unknown criterion"


def render_custom_targeting(custom_targeting, names: NameResolver) -> Optional[str]:
    """Custom targeting as the Ad Manager UI reads it, using key and value names.

    "(tags is none of a, b) AND (userType is none of x)", with OR between branches.
    """
    if custom_targeting is None:
        return None
    operator = safe_get(custom_targeting, 'logicalOperator')
    parts = [_render_node(child, names) for child in _children(custom_targeting)]
    if not parts:
        return None
    if operator == 'OR':
        if len(parts) == 1:
            return parts[0]
        return " OR ".join(f"[{p}]" for p in parts)
    return " AND ".join(f"({p})" for p in parts)


def _custom_targeting(line_item):
    return safe_get(safe_get(line_item, 'targeting'), 'customTargeting')


# =============================================================================
# Lookups
# =============================================================================

def _resolve_key(client, key_name: str):
    service = client.get_service('CustomTargetingService')
    statement = client.create_statement().Where("name = :name").WithBindVariable('name', key_name)
    keys = fetch_all_pages(service.getCustomTargetingKeysByStatement, statement)
    active = [k for k in keys if safe_get(k, 'status') == 'ACTIVE']
    if not keys:
        return None, f"Custom targeting key '{key_name}' not found"
    if not active:
        return None, f"Custom targeting key '{key_name}' is not active (status {safe_get(keys[0], 'status')})"
    return active[0], None


def _resolve_value(client, key_id: int, key_name: str, value_name: str):
    service = client.get_service('CustomTargetingService')
    statement = (
        client.create_statement()
        .Where("customTargetingKeyId = :keyId AND name = :name")
        .WithBindVariable('keyId', key_id)
        .WithBindVariable('name', value_name)
    )
    values = fetch_all_pages(service.getCustomTargetingValuesByStatement, statement)
    active = [v for v in values if safe_get(v, 'status') == 'ACTIVE']
    if not values:
        return None, f"Value '{value_name}' not found under custom targeting key '{key_name}'"
    if not active:
        return None, (
            f"Value '{value_name}' of custom targeting key '{key_name}' is not active "
            f"(status {safe_get(values[0], 'status')})"
        )
    return active[0], None


def _orders_of_advertiser(client, advertiser_id: int) -> list:
    statement = (
        client.create_statement()
        .Where("advertiserId = :advertiserId")
        .WithBindVariable('advertiserId', int(advertiser_id))
    )
    return fetch_all_pages(client.get_service('OrderService').getOrdersByStatement, statement)


def _active_line_items(client, order_ids: list) -> list:
    service = client.get_service('LineItemService')
    statuses = ", ".join(f"'{s}'" for s in ACTIVE_LINE_ITEM_STATUSES)
    results = []
    for chunk in _chunks(sorted(order_ids)):
        statement = client.create_statement().Where(
            f"orderId IN ({', '.join(str(int(i)) for i in chunk)}) AND status IN ({statuses})"
        )
        results.extend(fetch_all_pages(service.getLineItemsByStatement, statement))
    return results


def _error_message(exc: Exception) -> str:
    """GAM's message for a rejected mutation, without the SOAP noise."""
    errors = getattr(exc, 'errors', None)
    if errors:
        parts = []
        for error in errors:
            reason = safe_get(error, 'errorString') or type(error).__name__
            field = safe_get(error, 'fieldPath')
            trigger = safe_get(error, 'trigger')
            text = reason
            if field:
                text += f" @ {field}"
            if trigger:
                text += f" (trigger: {trigger})"
            parts.append(text)
        return "; ".join(parts)
    return str(exc) or type(exc).__name__


# =============================================================================
# Tool
# =============================================================================

def exclude_key_value_for_advertiser(
    advertiser_id: int,
    key_name: str,
    value_name: str,
    confirm: bool = False,
    network_code: Optional[str] = None,
) -> dict:
    """Exclude a key-value from every running or upcoming line item of an advertiser.

    In every OR branch of each line item's custom targeting, the value is
    added to the "<key> is none of ..." rule, or that rule is created. With
    confirm=False nothing is changed and the plan is returned.
    """
    client = get_gam_client(network_code=network_code)

    key, error = _resolve_key(client, key_name)
    if error:
        return {"error": error}
    key_id = int(safe_get(key, 'id'))

    value, error = _resolve_value(client, key_id, key_name, value_name)
    if error:
        return {"error": error}
    value_id = int(safe_get(value, 'id'))

    orders = _orders_of_advertiser(client, advertiser_id)
    order_names = {int(safe_get(o, 'id')): safe_get(o, 'name') for o in orders}
    line_items = _active_line_items(client, list(order_names)) if order_names else []

    names = NameResolver(client)
    names.add_key(key_id, safe_get(key, 'name'))
    names.add_value(value_id, safe_get(value, 'name'))
    names.load(_custom_targeting(li) for li in line_items)

    service = client.get_service('LineItemService')
    entries = []
    for li in line_items:
        li_id = safe_get(li, 'id')
        entry = {
            "order_id": safe_get(li, 'orderId'),
            "order_name": order_names.get(int(safe_get(li, 'orderId') or 0)),
            "id": li_id,
            "name": safe_get(li, 'name'),
            "status": safe_get(li, 'status'),
            "action": None,
            "before": render_custom_targeting(_custom_targeting(li), names),
            "after": None,
            "error": None,
        }
        entries.append(entry)

        try:
            action = apply_exclusion(li, key_id, value_id)
        except UnsupportedTargeting as exc:
            entry.update(action=ACTION_FAILED, after=entry["before"], error=str(exc))
            continue
        entry["action"] = action
        entry["after"] = render_custom_targeting(_custom_targeting(li), names)

        if not confirm or action == ACTION_UNCHANGED:
            continue

        # Errors raised here mean GAM rejected this line item; the rest still run.
        try:
            updated = service.updateLineItems([li])
        except Exception as exc:
            logger.warning("Excluding %s=%s from line item %s failed: %s", key_name, value_name, li_id, exc)
            entry.update(action=ACTION_FAILED, after=entry["before"], error=_error_message(exc))
            continue
        if not updated:
            entry.update(action=ACTION_FAILED, after=entry["before"], error="updateLineItems returned no line item")
            continue

        logger.info(
            "Excluded %s=%s (key %s, value %s) from line item %s: %s",
            key_name, value_name, key_id, value_id, li_id, action,
        )
        # The update has been applied; a formatting failure must not read as a failed update.
        try:
            returned = updated[0]
            names.load([_custom_targeting(returned)])
            entry["after"] = render_custom_targeting(_custom_targeting(returned), names)
        except Exception:
            logger.exception("Line item %s updated, but formatting the response failed", li_id)
            entry["warning"] = (
                "The update was applied, but the updated targeting could not be read back. "
                "Use get_line_item or the UI to check; do not treat this as a failure."
            )

    summary = {
        "to_change": sum(e["action"] in (ACTION_VALUE_ADDED, ACTION_RULE_CREATED) for e in entries),
        "unchanged": sum(e["action"] == ACTION_UNCHANGED for e in entries),
        "failed": sum(e["action"] == ACTION_FAILED for e in entries),
    }
    return {
        "advertiser_id": advertiser_id,
        "key": {"id": key_id, "name": safe_get(key, 'name')},
        "value": {"id": value_id, "name": safe_get(value, 'name')},
        "confirmed": bool(confirm),
        "summary": summary,
        "line_items": entries,
    }
