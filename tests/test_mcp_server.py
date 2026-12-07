"""The MCP adapter, exercised through a real in-memory MCP client session."""

import json

import respx
from mcp import Client

from agentgate.server import build_server
from tests.conftest import BASE_URL


async def test_list_tools_reflects_the_role(make_gateway):
    async with Client(build_server(make_gateway("viewer"))) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"list_orders", "get_order", "export_report"}
    assert tools["get_order"].annotations.read_only_hint is True
    assert tools["get_order"].input_schema["required"] == ["order_id"]


async def test_approval_hint_is_in_the_description(make_gateway):
    async with Client(build_server(make_gateway("operator"))) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert "Requires human approval" in tools["cancel_order"].description
    assert tools["cancel_order"].annotations.destructive_hint is True
    assert "Requires human approval" not in tools["list_orders"].description


@respx.mock
async def test_call_tool_round_trip(make_gateway):
    respx.get(f"{BASE_URL}/orders").respond(200, json=[{"id": "1"}])
    async with Client(build_server(make_gateway("viewer"))) as client:
        result = await client.call_tool("list_orders", {})
    assert result.is_error is False
    payload = json.loads(result.content[0].text)
    assert payload["outcome"] == "ok"
    assert payload["data"] == [{"id": "1"}]


async def test_pending_approval_is_an_error_result_with_instructions(make_gateway):
    async with Client(build_server(make_gateway("operator"))) as client:
        result = await client.call_tool("cancel_order", {"order_id": "1"})
    assert result.is_error is True
    payload = json.loads(result.content[0].text)
    assert payload["outcome"] == "pending_approval"
    assert f"agentgate approvals approve {payload['approval_id']}" in payload["message"]
