"""Tests for exclude_key_value_for_advertiser."""

import copy
import json
from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client
from googleads import ad_manager
from lxml import etree
from zeep import xsd

import gam_mcp.server as server
from gam_mcp.tools import targeting

TAGS = 111       # key "tags"
USER_TYPE = 222  # key "userType"
CHRISTMAS = 4

KEYS = {
    TAGS: {"id": TAGS, "name": "tags", "status": "ACTIVE"},
    USER_TYPE: {"id": USER_TYPE, "name": "userType", "status": "ACTIVE"},
}
VALUES = {
    1: {"id": 1, "customTargetingKeyId": TAGS, "name": "a", "status": "ACTIVE"},
    2: {"id": 2, "customTargetingKeyId": TAGS, "name": "b", "status": "ACTIVE"},
    CHRISTMAS: {"id": CHRISTMAS, "customTargetingKeyId": TAGS, "name": "christmas", "status": "ACTIVE"},
    9: {"id": 9, "customTargetingKeyId": USER_TYPE, "name": "x", "status": "ACTIVE"},
}

MUTATING = ("updateLineItems", "createLineItems", "performLineItemAction",
            "createCustomTargetingKeys", "createCustomTargetingValues",
            "updateCustomTargetingKeys", "updateCustomTargetingValues")


def crit(key_id, value_ids, operator="IS_NOT"):
    return {"xsi_type": "CustomCriteria", "keyId": key_id, "valueIds": list(value_ids), "operator": operator}


def and_set(*children):
    return {"xsi_type": "CustomCriteriaSet", "logicalOperator": "AND", "children": list(children)}


def or_set(*branches):
    return {"xsi_type": "CustomCriteriaSet", "logicalOperator": "OR", "children": list(branches)}


def audience(ids=(555,)):
    return {"xsi_type": "AudienceSegmentCriteria", "operator": "IS", "audienceSegmentIds": list(ids)}


def line_item(li_id, custom=None, order_id=1, status="DELIVERING"):
    tgt = {"inventoryTargeting": {"targetedAdUnits": [{"adUnitId": "1"}]}}
    if custom is not None:
        tgt["customTargeting"] = custom
    return {"id": li_id, "name": f"LI {li_id}", "orderId": order_id, "status": status, "targeting": tgt}


def _matches(item, query: str, binds: dict) -> bool:
    """Tiny evaluator for the queries this module sends."""
    if "name = :name" in query and item.get("name") != binds["name"]:
        return False
    if ":keyId" in query and item.get("customTargetingKeyId") != binds["keyId"]:
        return False
    return True


class FakeGam:
    """A mocked googleads client whose stored line items persist across calls."""

    def __init__(self, line_items, keys=KEYS, values=VALUES, orders=None, reject=None):
        self.line_items = {li["id"]: li for li in line_items}
        self.keys, self.values = keys, values
        self.orders = orders if orders is not None else [{"id": 1, "name": "Order 1", "advertiserId": 123}]
        self.reject = reject or {}
        self.queries = []

        self.client = MagicMock()
        self.client.create_statement.side_effect = lambda: ad_manager.StatementBuilder(version="v202608")
        self.services = {n: MagicMock(name=n) for n in ("CustomTargetingService", "OrderService", "LineItemService")}
        self.client.get_service.side_effect = self.services.__getitem__

        cts = self.services["CustomTargetingService"]
        cts.getCustomTargetingKeysByStatement.side_effect = self._keys
        cts.getCustomTargetingValuesByStatement.side_effect = self._values
        self.services["OrderService"].getOrdersByStatement.side_effect = self._orders
        lis = self.services["LineItemService"]
        lis.getLineItemsByStatement.side_effect = self._get_line_items
        lis.updateLineItems.side_effect = self._update

    @staticmethod
    def _binds(statement):
        return {v["key"]: v["value"]["value"] for v in statement.get("values") or []}

    @staticmethod
    def _id_list(query, field="id"):
        import re
        m = re.search(rf"\b{field} IN \(([^)]*)\)", query)
        return {int(x) for x in m.group(1).split(",")} if m else None

    def _keys(self, statement):
        q = statement["query"]
        self.queries.append(("keys", q))
        ids = self._id_list(q)
        items = [k for k in self.keys.values() if (ids is None or k["id"] in ids) and _matches(k, q, self._binds(statement))]
        return {"results": copy.deepcopy(items), "totalResultSetSize": len(items)}

    def _values(self, statement):
        q = statement["query"]
        self.queries.append(("values", q))
        ids = self._id_list(q)
        items = [v for v in self.values.values() if (ids is None or v["id"] in ids) and _matches(v, q, self._binds(statement))]
        return {"results": copy.deepcopy(items), "totalResultSetSize": len(items)}

    def _orders(self, statement):
        self.queries.append(("orders", statement["query"]))
        adv = self._binds(statement)["advertiserId"]
        items = [o for o in self.orders if o["advertiserId"] == adv]
        return {"results": copy.deepcopy(items), "totalResultSetSize": len(items)}

    def _get_line_items(self, statement):
        q = statement["query"]
        self.queries.append(("line_items", q))
        order_ids = self._id_list(q, "orderId")
        items = [li for li in self.line_items.values()
                 if li["orderId"] in order_ids and li["status"] in targeting.ACTIVE_LINE_ITEM_STATUSES]
        # Return copies, as the API would: the caller must not edit our store by reference
        return {"results": copy.deepcopy(items), "totalResultSetSize": len(items)}

    def _update(self, items):
        assert len(items) == 1, "one line item per updateLineItems call"
        li = items[0]
        if li["id"] in self.reject:
            raise self.reject[li["id"]]
        self.line_items[li["id"]] = copy.deepcopy(li)
        return [copy.deepcopy(li)]

    @property
    def update(self):
        return self.services["LineItemService"].updateLineItems

    def sent(self):
        return [call.args[0][0] for call in self.update.call_args_list]


@pytest.fixture
def gam():
    holder = {}

    def make(*line_items, **kwargs):
        holder["gam"] = FakeGam(list(line_items), **kwargs)
        return holder["gam"]

    with patch("gam_mcp.tools.targeting.get_gam_client", side_effect=lambda network_code=None: holder["gam"].client):
        yield make


def run(confirm=True, **kwargs):
    return targeting.exclude_key_value_for_advertiser(
        advertiser_id=kwargs.pop("advertiser_id", 123),
        key_name=kwargs.pop("key_name", "tags"),
        value_name=kwargs.pop("value_name", "christmas"),
        confirm=confirm,
        **kwargs,
    )


def by_id(result):
    return {e["id"]: e for e in result["line_items"]}


class TestBranchTable:
    """One test per row of the spec's table."""

    def test_rule_already_lists_value(self, gam):
        fake = gam(line_item(10, or_set(and_set(crit(TAGS, [1, CHRISTMAS])))))

        result = run()

        assert by_id(result)[10]["action"] == "unchanged"
        fake.update.assert_not_called()
        assert result["summary"] == {"to_change": 0, "unchanged": 1, "failed": 0}

    def test_rule_without_value_gets_value_appended(self, gam):
        fake = gam(line_item(10, or_set(and_set(crit(TAGS, [1, 2]), crit(USER_TYPE, [9])))))

        result = run()

        entry = by_id(result)[10]
        assert entry["action"] == "value_added"
        assert entry["before"] == "(tags is none of a, b) AND (userType is none of x)"
        assert entry["after"] == "(tags is none of a, b, christmas) AND (userType is none of x)"
        sent = fake.sent()[0]["targeting"]["customTargeting"]
        assert sent == or_set(and_set(crit(TAGS, [1, 2, CHRISTMAS]), crit(USER_TYPE, [9])))

    def test_no_rule_gets_rule_created(self, gam):
        fake = gam(line_item(10, or_set(and_set(crit(USER_TYPE, [9])))))

        result = run()

        entry = by_id(result)[10]
        assert entry["action"] == "rule_created"
        assert entry["after"] == "(userType is none of x) AND (tags is none of christmas)"
        sent = fake.sent()[0]["targeting"]["customTargeting"]
        assert sent == or_set(and_set(crit(USER_TYPE, [9]), crit(TAGS, [CHRISTMAS])))

    def test_is_rule_for_key_does_not_count(self, gam):
        """'tags is any of' is not the exclusion rule; a new IS_NOT rule is added."""
        fake = gam(line_item(10, or_set(and_set(crit(TAGS, [1], operator="IS")))))

        result = run()

        assert by_id(result)[10]["action"] == "rule_created"
        assert fake.sent()[0]["targeting"]["customTargeting"] == or_set(
            and_set(crit(TAGS, [1], operator="IS"), crit(TAGS, [CHRISTMAS]))
        )


class TestShapes:

    def test_two_branches_one_with_rule_one_without(self, gam):
        fake = gam(line_item(10, or_set(
            and_set(crit(TAGS, [1])),
            and_set(crit(USER_TYPE, [9])),
        )))

        result = run()

        entry = by_id(result)[10]
        assert entry["action"] == "rule_created"
        assert entry["before"] == "[(tags is none of a)] OR [(userType is none of x)]"
        assert entry["after"] == "[(tags is none of a, christmas)] OR [(userType is none of x) AND (tags is none of christmas)]"
        assert fake.sent()[0]["targeting"]["customTargeting"] == or_set(
            and_set(crit(TAGS, [1, CHRISTMAS])),
            and_set(crit(USER_TYPE, [9]), crit(TAGS, [CHRISTMAS])),
        )

    def test_non_custom_criteria_child_is_sent_back_unchanged(self, gam):
        segment = audience([555, 556])
        fake = gam(line_item(10, or_set(and_set(segment, crit(TAGS, [1])))))

        run()

        sent_branch = fake.sent()[0]["targeting"]["customTargeting"]["children"][0]
        assert sent_branch["children"][0] == segment
        assert sent_branch["children"][1] == crit(TAGS, [1, CHRISTMAS])

    def test_no_custom_targeting(self, gam):
        fake = gam(line_item(10))

        result = run()

        entry = by_id(result)[10]
        assert entry["action"] == "rule_created"
        assert entry["before"] is None
        assert entry["after"] == "(tags is none of christmas)"
        sent = fake.sent()[0]["targeting"]
        assert sent["customTargeting"] == or_set(and_set(crit(TAGS, [CHRISTMAS])))
        assert sent["inventoryTargeting"] == {"targetedAdUnits": [{"adUnitId": "1"}]}

    def test_unsupported_shape_is_failed_not_sent(self, gam):
        fake = gam(line_item(10, and_set(crit(TAGS, [1]))))

        result = run()

        assert by_id(result)[10]["action"] == "failed"
        assert "OR" in by_id(result)[10]["error"]
        fake.update.assert_not_called()


class TestZeepObjects:
    """The edit works in place on real zeep objects, leaving other children as read."""

    @staticmethod
    def _types():
        ns = "https://www.google.com/apis/ads/publisher/v202608"
        node = xsd.ComplexType(xsd.Sequence([]), qname=etree.QName(ns, "CustomCriteriaNode"))
        criteria = xsd.ComplexType(xsd.Sequence([
            xsd.Element("keyId", xsd.Long()),
            xsd.Element("valueIds", xsd.Long(), max_occurs="unbounded"),
            xsd.Element("operator", xsd.String()),
        ]), qname=etree.QName(ns, "CustomCriteria"))
        segment = xsd.ComplexType(xsd.Sequence([
            xsd.Element("operator", xsd.String()),
            xsd.Element("audienceSegmentIds", xsd.Long(), max_occurs="unbounded"),
        ]), qname=etree.QName(ns, "AudienceSegmentCriteria"))
        crit_set = xsd.ComplexType(xsd.Sequence([
            xsd.Element("logicalOperator", xsd.String()),
            xsd.Element("children", node, max_occurs="unbounded"),
        ]), qname=etree.QName(ns, "CustomCriteriaSet"))
        return criteria, segment, crit_set

    def test_in_place_edit(self):
        criteria, segment, crit_set = self._types()
        seg = segment(operator="IS", audienceSegmentIds=[555])
        tags_rule = criteria(keyId=TAGS, valueIds=[1], operator="IS_NOT")
        branch_a = crit_set(logicalOperator="AND", children=[seg, tags_rule])
        branch_b = crit_set(logicalOperator="AND", children=[criteria(keyId=USER_TYPE, valueIds=[9], operator="IS_NOT")])
        root = crit_set(logicalOperator="OR", children=[branch_a, branch_b])
        li = {"targeting": {"customTargeting": root}}

        assert targeting.apply_exclusion(li, TAGS, CHRISTMAS) == "rule_created"

        assert branch_a.children[0] is seg
        assert seg.audienceSegmentIds == [555]
        assert tags_rule.valueIds == [1, CHRISTMAS]
        assert branch_b.children[1] == crit(TAGS, [CHRISTMAS])
        assert targeting.apply_exclusion(li, TAGS, CHRISTMAS) == "unchanged"


class TestDryRunAndRerun:

    def test_confirm_false_calls_no_mutating_method(self, gam):
        fake = gam(
            line_item(10, or_set(and_set(crit(TAGS, [1])))),
            line_item(11),
        )

        result = run(confirm=False)

        assert result["confirmed"] is False
        assert result["summary"] == {"to_change": 2, "unchanged": 0, "failed": 0}
        assert by_id(result)[10]["after"] == "(tags is none of a, christmas)"
        for service in fake.services.values():
            for name in MUTATING:
                getattr(service, name).assert_not_called()

    def test_second_run_reports_everything_unchanged(self, gam):
        fake = gam(
            line_item(10, or_set(and_set(crit(TAGS, [1])), and_set(crit(USER_TYPE, [9])))),
            line_item(11),
            line_item(12, or_set(and_set(crit(TAGS, [CHRISTMAS])))),
        )

        first = run()
        assert first["summary"] == {"to_change": 2, "unchanged": 1, "failed": 0}
        assert fake.update.call_count == 2

        second = run()
        assert second["summary"] == {"to_change": 0, "unchanged": 3, "failed": 0}
        assert {e["action"] for e in second["line_items"]} == {"unchanged"}
        assert fake.update.call_count == 2


class TestSelection:

    def test_queries(self, gam):
        fake = gam(
            line_item(10, order_id=1),
            line_item(20, order_id=2, status="COMPLETED"),
            line_item(30, order_id=2, status="PAUSED"),
            orders=[
                {"id": 1, "name": "Order 1", "advertiserId": 123},
                {"id": 2, "name": "Order 2", "advertiserId": 123},
                {"id": 3, "name": "Other", "advertiserId": 999},
            ],
        )

        result = run(confirm=False)

        assert sorted(e["id"] for e in result["line_items"]) == [10, 30]
        assert by_id(result)[30]["order_name"] == "Order 2"
        li_query = next(q for kind, q in fake.queries if kind == "line_items")
        assert "orderId IN (1, 2)" in li_query
        assert "status IN ('DELIVERING', 'READY', 'INACTIVE', 'PAUSED')" in li_query
        assert any(kind == "orders" and "advertiserId = :advertiserId" in q for kind, q in fake.queries)

    def test_names_resolved_in_batches(self, gam):
        fake = gam(*[line_item(i, or_set(and_set(crit(TAGS, [1, 2]), crit(USER_TYPE, [9])))) for i in range(10, 20)])

        run(confirm=False)

        # Key lookup by name + one batch for keys; value lookup by name + one batch per key
        assert sum(kind == "keys" for kind, _ in fake.queries) == 2
        assert sum(kind == "values" for kind, _ in fake.queries) == 3

    def test_advertiser_without_orders(self, gam):
        fake = gam(orders=[])

        result = run()

        assert result["line_items"] == []
        fake.services["LineItemService"].getLineItemsByStatement.assert_not_called()


class TestFailures:

    def test_rejected_line_item_is_failed_others_still_run(self, gam):
        class FakeApiError(Exception):
            errors = [{"errorString": "InventoryUnitError.FORECAST_NOT_AVAILABLE", "fieldPath": "lineItem[0].targeting", "trigger": None}]

        fake = gam(line_item(10), line_item(11), reject={10: FakeApiError("boom")})

        result = run()

        assert by_id(result)[10]["action"] == "failed"
        assert by_id(result)[10]["error"] == "InventoryUnitError.FORECAST_NOT_AVAILABLE @ lineItem[0].targeting"
        assert by_id(result)[10]["after"] == by_id(result)[10]["before"]
        assert by_id(result)[11]["action"] == "rule_created"
        assert result["summary"] == {"to_change": 1, "unchanged": 0, "failed": 1}
        assert fake.update.call_count == 2

    def test_formatting_failure_after_update_is_a_warning(self, gam):
        fake = gam(line_item(10))
        fake.update.side_effect = None
        fake.update.return_value = [object()]  # unreadable response

        with patch.object(targeting.NameResolver, "load", side_effect=[None, RuntimeError("bad")]):
            result = run()

        entry = by_id(result)[10]
        assert entry["action"] == "rule_created"
        assert entry["error"] is None
        assert "warning" in entry


class TestLookupErrors:

    def test_unknown_key(self, gam):
        fake = gam(line_item(10))

        result = run(key_name="nope")

        assert result == {"error": "Custom targeting key 'nope' not found"}
        fake.services["OrderService"].getOrdersByStatement.assert_not_called()

    def test_unknown_value(self, gam):
        gam(line_item(10))

        result = run(value_name="easter")

        assert result == {"error": "Value 'easter' not found under custom targeting key 'tags'"}

    def test_inactive_value(self, gam):
        values = dict(VALUES)
        values[CHRISTMAS] = {**VALUES[CHRISTMAS], "status": "INACTIVE"}
        fake = gam(line_item(10), values=values)

        result = run(value_name="christmas")

        assert "christmas" in result["error"] and "not active" in result["error"]
        fake.update.assert_not_called()

    def test_inactive_key(self, gam):
        keys = {**KEYS, TAGS: {**KEYS[TAGS], "status": "INACTIVE"}}
        gam(line_item(10), keys=keys)

        assert "not active" in run()["error"]

    def test_value_under_other_key_is_not_used(self, gam):
        values = {**VALUES, 77: {"id": 77, "customTargetingKeyId": USER_TYPE, "name": "christmas", "status": "ACTIVE"}}
        values.pop(CHRISTMAS)
        gam(line_item(10), values=values)

        assert "not found" in run()["error"]


class TestServerTool:

    async def test_hidden_in_read_only_mode(self):
        server.enable_read_only_mode()
        try:
            async with Client(server.mcp) as client:
                names = {t.name for t in await client.list_tools()}
        finally:
            server.mcp.enable(tags={server.WRITE_TAG})
        assert "exclude_key_value_for_advertiser" not in names

    @patch("gam_mcp.server.init_client")
    @patch("gam_mcp.server.targeting.exclude_key_value_for_advertiser", return_value={"summary": {}})
    async def test_defaults_to_dry_run(self, mock_tool, mock_init):
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "exclude_key_value_for_advertiser",
                {"advertiser_id": 123, "key_name": "tags", "value_name": "christmas"},
            )

        assert json.loads(result.content[0].text) == {"summary": {}}
        assert mock_tool.call_args.kwargs["confirm"] is False
