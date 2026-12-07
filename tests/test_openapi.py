import copy

import pytest

from agentgate.openapi import Risk, SpecError, parse_operations, tool_name
from tests.conftest import SPEC


def test_operation_ids_become_snake_case_tool_names(operations):
    assert [op.name for op in operations] == [
        "list_orders",
        "get_order",
        "cancel_order",
        "create_refund",
        "export_report",
    ]


def test_tool_name_falls_back_to_method_and_path():
    assert tool_name("get", "/users/{id}/posts", None) == "get_users_id_posts"


def test_risk_is_inferred_from_method_and_can_be_overridden(operations):
    risks = {op.name: op.risk for op in operations}
    assert risks["list_orders"] is Risk.READ
    assert risks["create_refund"] is Risk.WRITE
    assert risks["cancel_order"] is Risk.DESTRUCTIVE
    assert risks["export_report"] is Risk.READ  # x-agentgate-risk override


def test_path_level_parameters_are_inherited_and_required(operations):
    get_order = next(op for op in operations if op.name == "get_order")
    assert get_order.input_schema["required"] == ["order_id"]
    assert get_order.input_schema["additionalProperties"] is False


def test_auth_headers_are_never_exposed_to_the_agent(operations):
    list_orders = next(op for op in operations if op.name == "list_orders")
    assert "Authorization" not in list_orders.input_schema["properties"]
    assert [p.name for p in list_orders.params] == ["customer"]


def test_request_body_refs_are_resolved_inline(operations):
    refund = next(op for op in operations if op.name == "create_refund")
    body = refund.input_schema["properties"]["body"]
    assert "$ref" not in body
    assert body["required"] == ["order_id", "amount"]
    assert refund.input_schema["required"] == ["body"]


def test_recursive_refs_do_not_loop_forever():
    spec = copy.deepcopy(SPEC)
    spec["components"]["schemas"]["Refund"]["properties"]["parent"] = {
        "$ref": "#/components/schemas/Refund"
    }
    refund = next(op for op in parse_operations(spec) if op.name == "create_refund")
    parent = refund.input_schema["properties"]["body"]["properties"]["parent"]
    assert "recursive reference" in parent["description"]


def test_duplicate_tool_names_are_rejected():
    spec = copy.deepcopy(SPEC)
    spec["paths"]["/refunds"]["post"]["operationId"] = "listOrders"
    with pytest.raises(SpecError, match="duplicate tool name"):
        parse_operations(spec)


def test_remote_refs_are_rejected():
    spec = copy.deepcopy(SPEC)
    spec["paths"]["/refunds"]["post"]["requestBody"]["content"]["application/json"]["schema"] = {
        "$ref": "https://evil.example/schema.json"
    }
    with pytest.raises(SpecError, match="only local"):
        parse_operations(spec)
